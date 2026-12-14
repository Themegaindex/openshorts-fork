"""Completed videos should produce independent, recoverable, editable Shorts."""
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
from unittest.mock import Mock
import zipfile

import pytest

pytest.importorskip("fastapi")
from pydantic import ValidationError

import app
import shorts_worker


@pytest.fixture()
def parent(tmp_path, monkeypatch):
    folder = tmp_path / "parent"
    folder.mkdir()
    original = folder / "source.mp4"
    original.write_bytes(b"source")
    (folder / "long.mp4").write_bytes(b"clean")
    (folder / "subtitled_123_long.mp4").write_bytes(b"render")
    clip = {"video_type": "long", "output_filename": "long.mp4", "duration": 60,
            "video_url": "/videos/parent/subtitled_123_long.mp4",
            "segments": [{"start": 110, "end": 140}, {"start": 15, "end": 45}]}
    short = {"start": 4, "end": 21, "output_filename": "short.mp4"}
    transcript = {"language": "de", "segments": [{"words": [
        {"word": f" Wort{i}", "start": i, "end": i + .6} for i in range(165)
    ]}]}
    meta = {"long_videos": [clip], "shorts": [short], "transcript": transcript}
    app._safe_write_json(str(folder / "test_metadata.json"), meta)
    app._safe_write_json(str(folder / "subs_1_123.captions"), {
        "settings": {"preset": "redline", "size": 21, "color": "#38BDF8", "showStreaks": False},
    })
    app._save_clip_layers(str(folder), {"version": 2, "legacy_entries": {}, "clips": {
        "1": {"clean_source": "long.mp4", "current_render": "subtitled_123_long.mp4",
              "subtitle": {"path": "subs_1_123.captions", "preset": "redline"}},
    }})
    job = app._build_job_state("parent", output_dir=str(folder), status="completed")
    job.update(result={"clips": [short, clip]}, video_duration_seconds=165, artifacts={"source_video": str(original)})
    monkeypatch.setattr(app, "jobs", {"parent": job})
    monkeypatch.setattr(app, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(app, "job_queue", asyncio.Queue())
    monkeypatch.setattr(app, "job_state_locks", {})
    app._persist_job_state("parent")
    return folder


def _create(index=1, key="test-only", **options):
    return asyncio.run(app.create_short_batch("parent", index, app.CreateShortsRequest(**options), key))["job_id"]


def _config(child):
    return json.loads((Path(app.jobs[child]["output_dir"]) / "shorts_request.json").read_text(encoding="utf-8"))


def test_new_batch_uses_saved_style_and_no_secret_is_persisted(parent):
    before = {p.name: p.read_bytes() for p in parent.iterdir()}
    data = asyncio.run(app.list_short_batches("parent", 1))
    assert data["original"] and data["long"] and data["preset"] == "redline"
    child = _create(captions="inherit", length="15-30", count=3)
    assert app.job_queue.get_nowait() == child
    job, config = app.jobs[child], _config(child)
    assert config["input"] == str(parent / "source.mp4")
    assert config["style"]["show_streaks"] is False
    assert config["style"]["longform_mode"] is False
    assert config["style"]["highlight_color"] == "#38BDF8"
    assert config["style"]["font_size"] == 21
    assert config["used"] == [[4, 21]]
    assert job["env"]["GEMINI_API_KEY"] == "test-only"
    assert job["cmd"][2] == "shorts_worker.py"
    assert all("test-only" not in p.read_text(encoding="utf-8") for p in Path(job["output_dir"]).iterdir())
    with pytest.raises(app.HTTPException) as e:
        _create(source="long")
    assert e.value.status_code == 409
    assert before == {p.name: p.read_bytes() for p in parent.iterdir()}


def test_long_and_unused_sources_reuse_previous_source_ranges_after_restart(parent):
    child = _create(source="long", layout="zoom", captions="custom",
                    style={"preset": "orbit_chrome", "show_orbit": False, "font_size": 22})
    config = _config(child)
    assert config["input"] == str(parent / "long.mp4")
    assert config["style"] == {"preset": "orbit_chrome", "show_orbit": False, "font_size": 22}
    assert config["duration"] == 60
    app.jobs[child]["result"] = {"clips": [{"source_ranges": [[132, 140], [15, 27]]}]}
    app._mark_job_status(child, "completed")
    app.jobs.clear()
    app._recover_jobs_from_disk()
    saved, = asyncio.run(app.list_short_batches("parent", 1))["batches"]
    assert saved["job_id"] == child and saved["status"] == "completed"
    more = _config(_create(source="unused", captions="none"))
    assert more["used"] == [[4, 21], [132, 140], [15, 27]]
    assert more["style"] is None
    assert more["input"] == str(parent / "source.mp4")


def test_missing_original_never_silently_substitutes_another_source(parent):
    (parent / "source.mp4").unlink()
    data = asyncio.run(app.list_short_batches("parent", 1))
    assert data["long"] and not data["original"]
    for source in ("original", "unused"):
        with pytest.raises(app.HTTPException) as error:
            _create(source=source)
        assert error.value.status_code == 410
    _create(source="long")


def test_uploaded_original_must_belong_to_parent(parent, monkeypatch):
    uploads = parent.parent / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(app, "UPLOAD_DIR", str(uploads))
    job = app.jobs["parent"]
    for name in ("other_clip.mp4", "parent_clip.mp4"):
        (uploads / name).write_bytes(b"original")
        job["input_path"] = str(uploads / name)
        assert asyncio.run(app.list_short_batches("parent", 1))["original"] is name.startswith("parent_")


def test_incomplete_child_cannot_resume_as_a_normal_job(parent):
    child = _create()
    app.jobs.clear()
    app._recover_jobs_from_disk()
    assert app.jobs[child]["status"] == "failed"
    assert not app.jobs[child]["is_resumable"]
    with pytest.raises(app.HTTPException):
        asyncio.run(app._resume_job_internal(child))
    assert _create() != child


def test_unreadable_batch_manifest_does_not_break_server_recovery(parent):
    child = _create()
    job = app.jobs[child]
    job["result"] = {"clips": [{"video_url": "previous.mp4"}]}
    app._persist_job_state(child)
    (Path(job["output_dir"]) / "highlights_metadata.json").write_text("{", encoding="utf-8")
    app.jobs.clear()
    app._recover_jobs_from_disk()
    assert app.jobs[child]["status"] == "failed"
    assert app.jobs[child]["result"] == job["result"]
    assert app.jobs["parent"]["status"] == "completed"


def test_project_retention_and_combined_download_follow_child_versions(parent):
    child = _create()
    job = app.jobs[child]
    directory = Path(job["output_dir"])
    (directory / "new.mp4").write_bytes(b"latest")
    job["result"] = {"clips": [{"output_filename": "old.mp4", "video_url": f"/videos/{child}/new.mp4"}]}
    app._mark_job_status(child, "completed")
    response = asyncio.run(app.download_all_clips("parent"))
    with zipfile.ZipFile(response.path) as archive:
        assert sorted(archive.read(path) for path in archive.namelist()) == [b"latest", b"render"]
    asyncio.run(response.background())
    now = app._now_ts()
    old = now - app.JOB_RETENTION_SECONDS - 10
    for latest, older in [(directory, parent), (parent, directory)]:
        os.utime(older, (old, old))
        os.utime(latest, (now, now))
        assert app._retained_short_projects(now) == {"parent", child}
    assert not app._retained_short_projects(now + app.JOB_RETENTION_SECONDS + 1)


def test_invalid_requests_do_not_queue_work(parent):
    for options in ({"index": 0}, {"index": -1}, {"captions": "custom"}, {"key": None}):
        with pytest.raises(app.HTTPException):
            _create(**options)
    for options in ({"source": "other"}, {"count": 42}, {"length": "0-100"},
                    {"style": {"highlight_color": "invalid"}}):
        with pytest.raises(ValidationError):
            _create(**options)
    assert app.job_queue.empty()


@pytest.mark.parametrize("source", ["long", "original", "unused"])
def test_worker_publishes_only_finished_clips_and_can_remove_inherited_layer(parent, monkeypatch, source):
    child = _create(source=source, captions="inherit", count=3)
    job = app.jobs[child]
    directory = Path(job["output_dir"])
    pipeline = Mock()
    pipeline.JOB_REPORTER.operation = lambda *a, **k: nullcontext()
    pipeline._load_json_file = lambda p: app._read_json(str(p))
    pipeline._save_json_file = lambda p, data: app._safe_write_json(str(p), data)
    start = 2 if source == "long" else 60
    pipeline.get_viral_clips.return_value = {"clips_data": {"shorts": [
        {"start": start, "end": start + 18, "source_ranges": [[start, start + 18]]},
        {"start": 30, "end": 48},
    ]}}

    def render(clips, path, output, fmt, layout, *, completed_callback, video_title):
        assert fmt == "vertical" and layout == "smart"
        assert Path(path) == parent / ("long.mp4" if source == "long" else "source.mp4")
        clip = clips["shorts"][0]
        (Path(output) / clip["output_filename"]).write_bytes(b"clean")
        completed_callback(0, clip)
        raise RuntimeError("later clip failed")

    pipeline._render_shorts_clips = render
    monkeypatch.setattr(app, "probe_frame_size", lambda path: (1080, 1920))
    monkeypatch.setattr(app, "_render_stored_layers", lambda folder, entry, path: Path(path).write_bytes(b"styled"))
    with pytest.raises(RuntimeError, match="later clip"):
        shorts_worker.run_batch(pipeline, directory)
    pipeline.transcribe_video.assert_not_called()
    pipeline.download_youtube_video.assert_not_called()
    app._refresh_job_result(child, str(directory))
    partial_files = {p.name: p.read_bytes() for p in directory.iterdir()}
    with pytest.raises(app.HTTPException) as exc:
        asyncio.run(app.remove_clip_layer(app.RemoveLayerRequest(job_id=child, clip_index=0, layer="subtitle")))
    assert exc.value.status_code == 409
    assert partial_files == {p.name: p.read_bytes() for p in directory.iterdir()}
    app._mark_job_status(child, "failed", error_summary="later clip failed")
    result = job["result"]
    clip, = result["clips"]
    assert clip["layers"]["subtitle"]
    layer = app._load_clip_layers(str(directory))["clips"]["0"]
    plan = json.loads((directory / layer["subtitle"]["path"]).read_text(encoding="utf-8"))
    assert plan["settings"]["zone"]["bottom"] == .25
    assert plan["settings"]["color"] == "#38BDF8"
    assert plan["blocks"][0]["lines"][0].startswith("Wort112" if source == "long" else "Wort60")
    assert (directory / layer["clean_source"]).read_bytes() == b"clean"
    asyncio.run(app.remove_clip_layer(app.RemoveLayerRequest(job_id=child, clip_index=0, layer="subtitle")))
    assert job["result"]["clips"][0]["video_url"].endswith("/" + layer["clean_source"])
    assert not job["result"]["clips"][0]["layers"]["subtitle"]
    assert (parent / "long.mp4").read_bytes() == b"clean"
