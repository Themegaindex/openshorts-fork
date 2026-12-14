"""Disk-backed project policies and the read-only library inventory.

A long video and its derived batches share a single policy. Reading the
inventory never changes the lifetime of a project.
"""
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat

from security import MEDIA_EXTENSIONS, validate_id


DAY = 86400
POLICY_FILE = ".project.json"
SHARED = {"actor_uploads", "thumbnails"}


def ordinary(path, *, folder=False):
    """Do not follow directory junctions, symbolic links or special files."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode)


def job_directory(root, job_id):
    validate_id(job_id)
    path = Path(root).resolve() / job_id
    if job_id in SHARED or job_id.startswith("saas_") or not ordinary(path, folder=True):
        raise ValueError("Invalid project folder")
    return path


def owned_upload(directory, job):
    """Find only this job's copy, even if a different host wrote its path."""
    recorded = job.get("input_path")
    if not isinstance(recorded, str) or not recorded:
        return None
    name = PureWindowsPath(recorded).name
    if not name.startswith(job["job_id"] + "_") or Path(name).suffix.lower() not in MEDIA_EXTENSIONS:
        return None
    path = Path(directory).resolve() / name
    return path if ordinary(path) else None


def batch_parent(folder):
    """Fallback for a Shorts folder whose job state was lost during restart."""
    request = Path(folder) / "shorts_request.json"
    if not ordinary(request):
        return None
    try:
        data = json.loads(request.read_text(encoding="utf-8"))
        metadata = PureWindowsPath(data["metadata"])
        if metadata.name.endswith("_metadata.json"):
            return validate_id(metadata.parent.name)
    except (OSError, KeyError, TypeError, ValueError):
        return None


def groups(jobs):
    result = {}
    for key, job in jobs.items():
        if job.get("job_type", "clip_generator") == "clip_generator":
            parent = job.get("parent_job_id")
            result.setdefault(parent if isinstance(parent, str) and parent else key, []).append(key)
    return result


@dataclass(frozen=True)
class Policy:
    pinned: bool
    seconds: int
    activity: float
    busy: bool
    damaged: bool

    @property
    def expires(self):
        if self.pinned or self.busy or self.damaged:
            return None
        return self.activity + self.seconds


def policy(folder, members, default_seconds, busy):
    """Corrupt or unreadable preferences must never silently unpin a job."""
    path = folder / POLICY_FILE
    preferences = {}
    damaged = False
    try:
        if os.path.lexists(path):
            if not ordinary(path):
                raise ValueError
            preferences = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(preferences, dict) or type(preferences.get("pinned")) is not bool:
                raise ValueError
            seconds = preferences["seconds"]
            if type(seconds) is not int or seconds <= 0:
                raise ValueError
        else:
            seconds = default_seconds
        last_open = float(preferences.get("activity", 0))
        if not math.isfinite(last_open):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        damaged, preferences, seconds, last_open = True, {}, default_seconds, 0
    # Successful edits persist updated_at on the affected job, including
    # children. Old jobs may only have their original directory timestamp.
    activity = last_open
    for job in members:
        try:
            stamp = float(job.get("updated_at") or job.get("finished_at") or job.get("created_at")
                          or folder.stat().st_mtime)
            if not math.isfinite(stamp) or stamp < 0:
                raise ValueError
            activity = max(activity, stamp)
        except (ValueError, TypeError, OverflowError, OSError):
            damaged = True
    return Policy(preferences.get("pinned", False), seconds, activity, busy, damaged)


def media_files(folder, job):
    clips = (job.get("result") or {}).get("clips") or []
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        raw = str(clip.get("video_url") or clip.get("output_filename") or "")
        name = os.path.basename(raw.split("?", 1)[0])
        if name and ordinary(folder / name) and (folder / name).stat().st_size > 0:
            yield clip, name


def project_title(job):
    clips = [c for c in (job.get("result") or {}).get("clips") or [] if isinstance(c, dict)]
    long_clip = next((c for c in clips if c.get("video_type") == "long"), {})
    first = clips[0] if clips else {}
    return str(long_clip.get("title") or job.get("input_filename")
               or first.get("video_title_for_youtube_short") or first.get("title")
               or "Videoprojekt")[:220]


def storage(roots, extra=()):
    """Count regular files once. Never leave the application's own folders."""
    used = 0
    seen = set()
    stack = [*roots, *extra]
    while stack:
        path = stack.pop()
        try:
            if ordinary(path, folder=True):
                stack.extend(path.iterdir())
            elif ordinary(path):
                info = path.stat(follow_symlinks=False)
                identity = (info.st_dev, info.st_ino) if info.st_ino else path
                if identity not in seen:
                    seen.add(identity)
                    used += info.st_size
        except OSError:
            # A render or an edit may have replaced a file during the scan.
            continue
    return used


def inventory(root, rows):
    """Off the event loop: scan sizes from the snapshot prepared by the API."""
    projects = []
    for row, folders, uploads in rows:
        row["bytes"] = storage(folders, uploads)
        projects.append(row)
    disk = shutil.disk_usage(root)
    projects.sort(key=lambda p: (p["pinned"], p["activity"]), reverse=True)
    return {"projects": projects, "storage": {
        "project_bytes": sum(p["bytes"] for p in projects),
        "used_bytes": disk.used, "free_bytes": disk.free, "total_bytes": disk.total,
    }}
