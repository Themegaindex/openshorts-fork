"""Only disposable project folders are used for lifecycle and deletion tests."""
import asyncio
import json
import os
from pathlib import Path
import threading
import time

import pytest

pytest.importorskip("fastapi")
from pydantic import ValidationError

import app
import project_library as library


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name in ("OUTPUT_DIR", "UPLOAD_DIR", "THUMBNAILS_DIR", "JOB_TOMBSTONE_DIR"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(app, name, str(folder))
    for name in ("jobs", "publish_jobs", "thumbnail_sessions", "saas_jobs", "project_readers",
                 "clip_operation_locks", "job_state_locks", "job_resume_locks", "job_processes"):
        monkeypatch.setattr(app, name, {})
    monkeypatch.setattr(app, "JOB_RETENTION_SECONDS", library.DAY)
    upload = Path(app.UPLOAD_DIR) / "parent_input.mp4"
    upload.write_bytes(b"input")
    for job_id in ["parent", "batch"]:
        folder = Path(app.OUTPUT_DIR) / job_id
        folder.mkdir()
        (folder / "result.mp4").write_bytes(b"video")
        clip = {"output_filename": "result.mp4", "video_url": f"/videos/{job_id}/result.mp4"}
        job = app._build_job_state(job_id, output_dir=str(folder), status="completed", input_path=str(upload))
        if job_id == "parent":
            clip.update(video_type="long", title="Vortrag", segments=[{"start": 10, "end": 75}])
            job["source_url"] = "https://example.invalid/private"
        else:
            job.update(parent_job_id="parent", parent_clip_index=0)
        job.update(result={"clips": [clip]}, raw_logs=[{"message": "PRIVATE"}])
        app.jobs[job_id] = job
        app._persist_job_state(job_id)
    return Path(app.OUTPUT_DIR) / "parent"


def row():
    data = asyncio.run(app.list_projects())
    only, = data["projects"]
    assert only["bytes"] == data["storage"]["project_bytes"]
    assert data["storage"]["free_bytes"] >= 0
    return only


def save(**kwargs):
    asyncio.run(app.update_project("parent", app.ProjectSettings(**kwargs)))


def remove(target, activity):
    return asyncio.run(app.remove_project("parent", app.ProjectRemoval(target=target, activity=activity)))


def sweep(monkeypatch, now):
    calls = []

    async def once(seconds):
        if calls:
            raise asyncio.CancelledError
        calls.append(seconds)

    with monkeypatch.context() as m:
        m.setattr(app.time, "time", lambda: now)
        m.setattr(app.asyncio, "sleep", once)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(app.cleanup_jobs())


def test_inventory_after_restart_groups_child_and_counts_upload_once(project):
    app.jobs.clear()
    app._recover_jobs_from_disk()
    info = row()
    assert info["longs"] == info["shorts"] == 1
    assert info["id"] == "parent" and info["title"] == "Vortrag"
    assert info["preview"] == "/videos/parent/result.mp4"
    assert info["bytes"] == sum(f.stat().st_size for f in project.parent.parent.rglob("*") if f.is_file())
    assert info["original_bytes"] == 5
    assert "private" not in json.dumps(info).lower()
    assert row()["activity"] == info["activity"]


@pytest.mark.parametrize("days", [1, 3, 7, 30])
def test_pin_and_period_persist_through_restart_and_protect_upload(project, monkeypatch, days):
    now = time.time() + 10
    monkeypatch.setattr(app, "_now_ts", lambda: now)
    save(pinned=True, days=days)
    app.jobs.clear()
    app._recover_jobs_from_disk()
    info = row()
    assert info["pinned"] and info["expires"] is None
    sweep(monkeypatch, now + 90 * library.DAY)
    assert project.exists() and (project.parent / "batch").exists()
    assert Path(app.jobs["parent"]["input_path"]).exists()
    now += 90 * library.DAY
    save(pinned=False)
    assert row()["expires"] == now + days * library.DAY
    sweep(monkeypatch, now + days * library.DAY - 1)
    assert len(app.jobs) == 2
    sweep(monkeypatch, now + days * library.DAY + 1)
    assert not app.jobs and not project.exists()
    assert not (project.parent / "batch").exists()
    assert not (Path(app.UPLOAD_DIR) / "parent_input.mp4").exists()


def test_expiry_extended_on_open_and_successful_child_edit(project, monkeypatch):
    before = row()
    now = before["activity"] + 500
    monkeypatch.setattr(app, "_now_ts", lambda: now)
    opened = asyncio.run(app.open_project("parent"))
    assert opened["status"] == "completed" and opened["result"]["clips"][0]["title"] == "Vortrag"
    assert row()["expires"] == before["expires"] + 500
    now += 3600
    batch = app.jobs["batch"]
    app._safe_write_json(str(project.parent / "batch" / "test_metadata.json"), {"shorts": batch["result"]["clips"]})
    app._update_clip_version("batch", 0, "/videos/batch/result.mp4")
    assert row()["expires"] == now + library.DAY
    with pytest.raises(ValidationError):
        app.ProjectSettings(days=2)


def test_removing_original_keeps_edit_and_child_files(project):
    activity = row()["activity"]
    save(pinned=True)
    with pytest.raises(app.HTTPException):
        remove("project", row()["activity"])
    with pytest.raises(app.HTTPException):
        remove("original", activity - 1)
    remove("original", row()["activity"])
    assert not Path(app.jobs["parent"]["input_path"]).exists()
    assert row()["original_bytes"] == 0
    assert row()["longs"] == row()["shorts"] == 1
    assert (project / "result.mp4").read_bytes() == b"video"


def test_invalid_or_shared_sources_cannot_be_removed(project, tmp_path):
    job = app.jobs["parent"]
    job["input_path"] = None
    (project / "clean.mp4").write_bytes(b"clean")
    external = tmp_path / "external.mp4"
    external.write_bytes(b"outside")
    app._save_clip_layers(str(project), {"version": 2, "clips": {"0": {"clean_source": "clean.mp4"}}})
    for path in [project / "clean.mp4", project / "result.mp4", external]:
        job["artifacts"]["source_video"] = str(path)
        assert not row()["original_bytes"]
        with pytest.raises(app.HTTPException):
            remove("original", row()["activity"])
        assert path.exists()
    source = project / "movie.mp4"
    source.write_bytes(b"original copy")
    job["artifacts"]["source_video"] = str(source)
    remove("original", row()["activity"])
    assert not source.exists() and (project / "clean.mp4").exists()


def test_busy_project_is_protected_and_confirmed_removal_is_grouped(project, monkeypatch):
    old = row()["activity"]
    with app._read_project("batch"):
        assert row()["busy"]
        sweep(monkeypatch, old + 4 * library.DAY)
        assert len(app.jobs) == 2
        with pytest.raises(app.HTTPException):
            remove("project", old)
    lock = app._get_clip_operation_lock("batch", 0)
    asyncio.run(lock.acquire())
    with pytest.raises(app.HTTPException):
        remove("original", old)
    lock.release()
    with pytest.raises(app.HTTPException):
        asyncio.run(app.open_project("batch"))
    with pytest.raises(app.HTTPException):
        asyncio.run(app.open_project("../parent"))
    remove("project", old)
    assert not project.exists() and not (project.parent / "batch").exists()
    assert app._get_job_tombstone("parent")["status"] == "archived"
    assert not app.jobs


def test_bad_policy_is_never_an_implicit_unpin(project, monkeypatch):
    (project / library.POLICY_FILE).write_text("{", encoding="utf-8")
    info = row()
    assert info["damaged"] and info["expires"] is None
    sweep(monkeypatch, info["activity"] + 3 * library.DAY)
    assert len(app.jobs) == 2
    with pytest.raises(app.HTTPException):
        save(pinned=False)


def test_invalid_child_timestamp_cannot_discard_a_pinned_family(project, monkeypatch):
    save(pinned=True)
    app.jobs["batch"]["updated_at"] = "broken"
    app.jobs["batch"]["result"]["clips"].append(None)
    assert row()["pinned"] and row()["expires"] is None
    sweep(monkeypatch, time.time() + 40 * library.DAY)
    assert len(app.jobs) == 2 and Path(app.jobs["parent"]["input_path"]).exists()


def test_ongoing_artifact_upload_protects_files_without_hiding_their_size(project):
    async def upload():
        before = await app.list_projects()
        future = asyncio.get_running_loop().create_future()
        app.jobs["parent"]["artifact_upload"] = future
        info, = (await app.list_projects())["projects"]
        assert info["busy"] and info["bytes"] == before["storage"]["project_bytes"]
        assert "artifact_upload" not in app._serialize_job(app.jobs["parent"])
        with pytest.raises(app.HTTPException):
            await app.remove_project("parent", app.ProjectRemoval(target="project", activity=info["activity"]))
        future.set_result(None)
        assert not app._project_busy(["parent", "batch"])
    asyncio.run(upload())


def test_missing_state_does_not_forget_upload_of_pinned_project(project, monkeypatch):
    save(pinned=True)
    upload = Path(app.jobs["parent"]["input_path"])
    os.utime(upload, (1, 1))
    (project / "job_state.json").unlink()
    app.jobs.clear()
    app._recover_jobs_from_disk()
    sweep(monkeypatch, time.time() + 40 * library.DAY)
    assert project.exists() and upload.is_file()


def test_empty_long_render_does_not_permit_removing_last_original(project):
    (project / "result.mp4").write_bytes(b"")
    with pytest.raises(app.HTTPException):
        remove("original", row()["activity"])
    assert Path(app.jobs["parent"]["input_path"]).exists()


@pytest.mark.parametrize("broken", [None, "{", "[1]"])
def test_pin_protects_shorts_without_readable_state(project, monkeypatch, broken):
    save(pinned=True)
    batch = project.parent / "batch"
    state = batch / "job_state.json"
    if broken is None:
        state.unlink()
    else:
        state.write_text(broken, encoding="utf-8")
    app._safe_write_json(str(batch / "shorts_request.json"), {"metadata": "/app/output/parent/movie_metadata.json"})
    app.jobs.clear()
    app._recover_jobs_from_disk()
    sweep(monkeypatch, time.time() + 40 * library.DAY)
    assert (batch / "result.mp4").is_file()
    assert project.exists()


def test_pinned_upload_across_windows_and_docker_paths(project, monkeypatch):
    save(pinned=True)
    upload = Path(app.jobs["parent"]["input_path"])
    app.jobs["parent"].update(input_path=r"C:\old\uploads\parent_input.mp4", output_dir="/app/output/parent")
    app._safe_write_json(str(project / "job_state.json"), app._serialize_job(app.jobs["parent"]))
    app.jobs["batch"]["input_path"] = app.jobs["parent"]["input_path"]
    app._persist_job_state("batch")
    app.jobs.clear()
    app._recover_jobs_from_disk()
    sweep(monkeypatch, time.time() + 40 * library.DAY)
    assert upload.is_file() and row()["original_bytes"] == 5
    assert Path(app.jobs["parent"]["output_dir"]).resolve() == project.resolve()
    assert asyncio.run(app.list_short_batches("parent", 0))["original"]
    save(pinned=False)
    remove("project", row()["activity"])
    assert not upload.exists()


def test_shorter_project_expiry_removes_owned_upload_with_project(project, monkeypatch):
    monkeypatch.setattr(app, "JOB_RETENTION_SECONDS", 7 * library.DAY)
    save(days=1)
    upload = Path(app.jobs["parent"]["input_path"])
    other = upload.with_name("unrelated.mp4")
    other.write_bytes(b"other")
    sweep(monkeypatch, time.time() + 2 * library.DAY)
    assert not upload.exists() and not project.exists()
    assert other.exists()


def test_locked_upload_keeps_entire_project_available_for_retry(project, monkeypatch):
    upload = Path(app.jobs["parent"]["input_path"])
    real_unlink = Path.unlink

    def locked(path, *args, **kwargs):
        if path == upload:
            raise PermissionError("in use")
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", locked)
        with pytest.raises(app.HTTPException) as error:
            remove("project", row()["activity"])
        assert error.value.status_code == 409
    assert upload.is_file() and project.is_dir() and (project.parent / "batch").is_dir()
    remove("project", row()["activity"])
    assert not upload.exists() and not app.jobs


def test_failed_media_upload_is_counted_and_removed(project):
    job = app.jobs["parent"]
    upload = Path(job["input_path"]).rename(Path(app.UPLOAD_DIR) / "parent_input.mp3")
    job.update(input_path=str(upload), status="failed", result=None)
    app._persist_job_state("parent")
    assert row()["bytes"] == sum(f.stat().st_size for f in project.parent.parent.rglob("*") if f.is_file())
    remove("project", row()["activity"])
    assert not upload.exists()


def test_missing_parent_ends_batch_polling(project):
    remove("project", row()["activity"])
    with pytest.raises(app.HTTPException) as error:
        asyncio.run(app.list_short_batches("parent", 0))
    assert error.value.status_code in {404, 410}


def test_aborted_archive_does_not_leave_partial_zip(project, monkeypatch):
    app._safe_write_json(str(project / "test_metadata.json"), {"long_videos": app.jobs["parent"]["result"]["clips"]})

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(app.zipfile.ZipFile, "write", fail)
    with pytest.raises(OSError):
        asyncio.run(app.download_all_clips("parent"))
    assert not list(project.glob("*.zip"))
    assert not app._project_busy(["parent", "batch"])


def test_archive_keeps_child_version_until_copied(project, monkeypatch):
    app._safe_write_json(str(project / "test_metadata.json"), {"long_videos": app.jobs["parent"]["result"]["clips"]})
    copying, finish = threading.Event(), threading.Event()
    write = app.zipfile.ZipFile.write

    def pause(archive, file, *args, **kwargs):
        copying.set()
        assert finish.wait(5)
        write(archive, file, *args, **kwargs)

    async def replace():
        # A concurrent layer commit prunes the previous version under this lock.
        async with app._get_job_state_lock("batch"):
            (project.parent / "batch" / "result.mp4").unlink()

    async def run():
        download = asyncio.create_task(app.download_all_clips("parent"))
        assert await asyncio.to_thread(copying.wait, 5)
        edit = asyncio.create_task(replace())
        await asyncio.sleep(0)
        finish.set()
        archive, _ = await asyncio.gather(download, edit)
        with app.zipfile.ZipFile(archive.path) as files:
            assert len(files.namelist()) == 2
        await archive.background()
        assert not app._project_busy(["parent", "batch"])

    monkeypatch.setattr(app.zipfile.ZipFile, "write", pause)
    asyncio.run(run())
