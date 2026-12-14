import time
import cv2
import subprocess
import argparse
import glob
import re
import sys
import math
import threading
import os
import copy
from contextlib import contextmanager
from scenedetect import SceneManager
from scenedetect.detectors import ContentDetector
# PySceneDetect 0.7 removed VideoManager; 0.6+ provides open_video. Support
# both so fresh installs and existing venvs keep working.
try:
    from scenedetect import open_video
except ImportError:
    open_video = None
try:
    from scenedetect import VideoManager
except ImportError:
    VideoManager = None
from ultralytics import YOLO
import numpy as np
from tqdm import tqdm
# OpenShorts does not require third-party yt-dlp plugins. Disable globally
# installed providers by default so a stale bgutil installation cannot make
# every YouTube request probe a nonexistent localhost service on port 4416.
# An advanced user can explicitly opt back in with YTDLP_NO_PLUGINS="".
os.environ.setdefault("YTDLP_NO_PLUGINS", "1")
import yt_dlp
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision as mp_vision
from dotenv import load_dotenv
import json
import shutil
from typing import Optional
import caption_placement
import frame_sampler
import longform
import video_encoding
import whisper_runtime
from youtube_download import (
    DownloadSizeExceeded, YouTubeDownloadError, YouTubeTransfer, open_youtube_dl,
    youtube_auth_attempts, youtube_base_options, youtube_failure_message,
    youtube_format_spec, youtube_video_formats,
)

# OS advisory file locks for the shared ETA history (_job_stats_file_lock).
import advisory_lock
from pydantic import BaseModel
from clip_selection import (
    build_transcript_windows,
    choose_distinct_clips,
    selection_limits,
    snap_clip_to_words,
)
from media_audio import extract_audio_track
from render_planning import (
    SceneLayoutDecision,
    decide_scene_layout_detailed,
    inherit_split_centers,
    sample_scene_frames,
    smooth_scene_strategies,
    split_crop_windows,
)
from speaker_tracking import (
    FallbackThrottle, SpeakerTracker, TargetState, effective_detect_stride, person_fallback_due,
)
from video_formats import (
    CANONICAL_OUTPUT_FORMATS,
    EVEN_PAD_FILTER,
    OUTPUT_FORMAT_CHOICES,
    delivery_dimensions,
    delivery_scale_filter,
    delivery_width_from_env,
    fit_even_output_dimensions,
    normalize_output_format,
    output_aspect_ratio,
    resize_interpolation,
    upscale_interpolation_from_env,
)

import warnings
warnings.filterwarnings("ignore", category=UserWarning, module='google.protobuf')

# Load environment variables
load_dotenv()

# --- Constants ---
ASPECT_RATIO = 9 / 16
OUTPUT_FORMATS = CANONICAL_OUTPUT_FORMATS
LAYOUT_STYLES = ("smart", "zoom", "wide")


def _env_flag(name, default):
    raw = os.environ.get(name, "").strip().lower()
    return default if not raw else raw not in ("0", "false", "off", "no")


def _env_number(name, default, cast, minimum):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, cast(raw))
    except ValueError:
        print(f"⚠️ {name}={raw!r} is not a number; using {default}.")
        return default


# Reframe speedups. REFRAME_FAST=0 restores every legacy reframe path; each
# variable below switches off one speedup on its own.
REFRAME_FAST = _env_flag("REFRAME_FAST", True)


def _fast_or_legacy(fast, legacy):
    return fast if REFRAME_FAST else legacy


# Scene-analysis samples are read in one forward pass (0 = one seek each).
REFRAME_SAMPLE_MAX_FORWARD = _env_number(
    "REFRAME_SAMPLE_MAX_FORWARD", _fast_or_legacy(frame_sampler.MAX_FORWARD, 0), int, 0)
# Frames between TRACK face detections (the tracker itself works in seconds).
REFRAME_DETECT_STRIDE = _env_number("REFRAME_DETECT_STRIDE", _fast_or_legacy(4, 2), int, 1)
# Minimum video-time gap between YOLO person-fallback runs while LOST.
REFRAME_YOLO_INTERVAL_SECONDS = _env_number(
    "REFRAME_YOLO_INTERVAL_SECONDS", _fast_or_legacy(0.3, 0.0), float, 0.0)
# Blurred backdrops are computed at 1/N size and scaled up (1 = full size).
REFRAME_BLUR_DOWNSCALE = _env_number("REFRAME_BLUR_DOWNSCALE", _fast_or_legacy(4, 1), int, 1)
# Frames decoded ahead on a worker thread in the frame loop (0 = off).
REFRAME_DECODE_PREFETCH = _env_number("REFRAME_DECODE_PREFETCH", _fast_or_legacy(4, 0), int, 0)
LONGFORM_BLUR_DOWNSCALE = _env_number("LONGFORM_BLUR_DOWNSCALE", _fast_or_legacy(4, 1), int, 1)
# GaussianBlur((51, 51), 0) derives sigma 0.3*((51-1)*0.5-1)+0.8 = 8.0.
GENERAL_BLUR_KSIZE = 51
GENERAL_BLUR_SIGMA = 8.0
# Vertical/square shorts ship at a fixed platform size (1080x1920 / 1080x1080)
# instead of the raw crop size. SHORTS_DELIVERY_WIDTH=0 restores the old size.
SHORTS_DELIVERY_WIDTH = delivery_width_from_env()
# Resampler when a crop must grow (720p-1440p sources).
SHORTS_UPSCALE_INTERPOLATION = upscale_interpolation_from_env()
_CV2_INTERPOLATION_NAMES = {
    "lanczos": "INTER_LANCZOS4",
    "cubic": "INTER_CUBIC",
    "linear": "INTER_LINEAR",
}
# Watermark: subtle centered overlay so rendered clips can't be re-uploaded as
# someone else's work. Configure via env; WATERMARK_TEXT wins over the image.
WATERMARK_ENABLED = os.environ.get("WATERMARK_ENABLED", "1").strip().lower() not in ("0", "false", "off", "no")
WATERMARK_TEXT = os.environ.get("WATERMARK_TEXT", "").strip()
WATERMARK_IMAGE = os.environ.get("WATERMARK_IMAGE", "").strip()
try:
    WATERMARK_OPACITY = min(0.5, max(0.01, float(os.environ.get("WATERMARK_OPACITY", "0.08"))))
except ValueError:
    WATERMARK_OPACITY = 0.08
try:
    WATERMARK_WIDTH_FRACTION = min(0.9, max(0.1, float(os.environ.get("WATERMARK_WIDTH_FRACTION", "0.45"))))
except ValueError:
    WATERMARK_WIDTH_FRACTION = 0.45
GEMINI_MAX_ATTEMPTS = 3
EVENT_PREFIX = "__JOB_EVENT__"
HEARTBEAT_INTERVAL_SECONDS = int(os.environ.get("JOB_HEARTBEAT_INTERVAL_SECONDS", "5"))
GEMINI_SLOW_WARNING_SECONDS = int(os.environ.get("GEMINI_SLOW_WARNING_SECONDS", "180"))
GEMINI_REQUEST_TIMEOUT_SECONDS = int(os.environ.get("GEMINI_REQUEST_TIMEOUT_SECONDS", "600"))
GEMINI_MAX_TIMEOUT_SECONDS = int(os.environ.get("GEMINI_MAX_TIMEOUT_SECONDS", "900"))
GEMINI_REQUEST_TIMEOUT_SECONDS = min(GEMINI_REQUEST_TIMEOUT_SECONDS, GEMINI_MAX_TIMEOUT_SECONDS)
GEMINI_REQUEST_WATCHDOG_GRACE_SECONDS = max(
    10,
    int(os.environ.get("GEMINI_REQUEST_WATCHDOG_GRACE_SECONDS", "30")),
)
GEMINI_WINDOW_SECONDS = int(os.environ.get("GEMINI_WINDOW_SECONDS", "90"))
GEMINI_WINDOW_OVERLAP_SECONDS = int(os.environ.get("GEMINI_WINDOW_OVERLAP_SECONDS", "30"))
# Analysis model, overridable per task (GEMINI_MODEL_ANALYSIS) or globally (GEMINI_MODEL).
GEMINI_ANALYSIS_MODEL = (
    os.environ.get("GEMINI_MODEL_ANALYSIS")
    or os.environ.get("GEMINI_MODEL")
    or "gemini-3-flash-preview"
)
GEMINI_SCORE_BATCH_SIZE = int(os.environ.get("GEMINI_SCORE_BATCH_SIZE", "8"))
GEMINI_DETAIL_BATCH_SIZE = int(os.environ.get("GEMINI_DETAIL_BATCH_SIZE", "4"))
GEMINI_SHORTLIST_LIMIT = int(os.environ.get("GEMINI_SHORTLIST_LIMIT", "10"))
GEMINI_LONG_VIDEO_SECONDS = float(os.environ.get("GEMINI_LONG_VIDEO_SECONDS", "7200"))
GEMINI_LONG_SHORTLIST_LIMIT = int(os.environ.get("GEMINI_LONG_SHORTLIST_LIMIT", "15"))
GEMINI_MAX_CLIPS = int(os.environ.get("GEMINI_MAX_CLIPS", "10"))
GEMINI_MAX_SCORE_RESCUE_CALLS = max(
    0,
    int(os.environ.get("GEMINI_MAX_SCORE_RESCUE_CALLS", "16")),
)
AUTO_FULL_VIDEO_FALLBACK_MAX_SECONDS = max(
    0.0,
    float(os.environ.get("AUTO_FULL_VIDEO_FALLBACK_MAX_SECONDS", "1800")),
)
GEMINI_WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini_worker.py")
# A long video runs 8-10 minutes by default.
LONGFORM_TARGET_MIN_SECONDS = float(
    os.environ.get("LONGFORM_MIN_OUTPUT_SECONDS", os.environ.get("LONGFORM_TARGET_MIN_SECONDS", "480"))
)
LONGFORM_TARGET_MAX_SECONDS = float(
    os.environ.get("LONGFORM_MAX_OUTPUT_SECONDS", os.environ.get("LONGFORM_TARGET_MAX_SECONDS", "600"))
)
# Auto only attempts a long video from sources of at least this length.
# Shorter sources would turn the best-of into nearly the full recording, so
# Auto stays with Shorts instead of burning a planning pass on it.
LONGFORM_MIN_SOURCE_SECONDS = float(os.environ.get("LONGFORM_MIN_SOURCE_SECONDS", "720"))
# The explicit Long mode keeps the lower physical bound: the user asked for a
# long video, so attempt it and let the quality gate decide. A source shorter
# than the minimum output can never yield a valid edit, so this bound follows
# the output minimum unless it is set explicitly.
LONGFORM_HARD_MIN_SOURCE_SECONDS = float(
    os.environ.get("LONGFORM_HARD_MIN_SOURCE_SECONDS", str(LONGFORM_TARGET_MIN_SECONDS))
)
LONGFORM_MIN_SEGMENT_SECONDS = float(os.environ.get("LONGFORM_MIN_SEGMENT_SECONDS", "20"))
LONGFORM_MAX_SEGMENT_SECONDS = float(os.environ.get("LONGFORM_MAX_SEGMENT_SECONDS", "240"))
LONGFORM_MAX_SEGMENTS = int(os.environ.get("LONGFORM_MAX_SEGMENTS", "12"))
LONGFORM_MAX_CHAPTERS = int(os.environ.get("LONGFORM_MAX_CHAPTERS", "6"))
# A best-of edit needs at least two distinct topics; one chapter means the
# planner (or the review pass dropping chapters) collapsed to a single-topic
# compilation. Set to 1 to allow genuinely single-topic sources.
LONGFORM_MIN_CHAPTERS = min(
    LONGFORM_MAX_CHAPTERS,
    max(1, int(os.environ.get("LONGFORM_MIN_CHAPTERS", "2"))),
)
LONGFORM_COLD_OPEN = os.environ.get("LONGFORM_COLD_OPEN", "1").strip().lower() not in ("0", "false", "off", "no")
_cold_open_max_requested = float(os.environ.get("LONGFORM_COLD_OPEN_MAX_SECONDS", "15"))
LONGFORM_COLD_OPEN_MAX_SECONDS = min(15.0, max(5.0, _cold_open_max_requested))
if LONGFORM_COLD_OPEN_MAX_SECONDS != _cold_open_max_requested:
    print(
        f"⚠️ LONGFORM_COLD_OPEN_MAX_SECONDS={_cold_open_max_requested:g} is outside the "
        f"supported 5-15s range; using {LONGFORM_COLD_OPEN_MAX_SECONDS:g}s."
    )
LONGFORM_STRONG_PAUSE_SECONDS = float(os.environ.get("LONGFORM_STRONG_PAUSE_SECONDS", "0.55"))
LONGFORM_PAUSE_FALLBACK_WINDOW_SECONDS = float(
    os.environ.get("LONGFORM_PAUSE_FALLBACK_WINDOW_SECONDS", "24")
)
LONGFORM_BOUNDARY_PADDING_SECONDS = float(os.environ.get("LONGFORM_BOUNDARY_PADDING_SECONDS", "0.20"))
LONGFORM_AUDIO_FADE_SECONDS = float(os.environ.get("LONGFORM_AUDIO_FADE_SECONDS", "0.01"))
LONGFORM_REVIEW_MIN_OVERALL_SCORE = int(os.environ.get("LONGFORM_REVIEW_MIN_OVERALL_SCORE", "85"))
LONGFORM_REVIEW_MIN_JOIN_SCORE = int(os.environ.get("LONGFORM_REVIEW_MIN_JOIN_SCORE", "80"))
# Two repairs by default: the second one is spent only when the fresh
# read-only review rejects the first repair (an hour of transcription
# should not be lost to one rejected repair).
LONGFORM_REVIEW_REPAIR_RETRIES = max(0, int(os.environ.get("LONGFORM_REVIEW_REPAIR_RETRIES", "2")))
LONGFORM_REVIEW_BOUNDARY_WINDOW_SECONDS = max(
    0.0,
    float(os.environ.get("LONGFORM_REVIEW_BOUNDARY_WINDOW_SECONDS", "75")),
)
LONGFORM_REVIEW_BOUNDARY_MAX_UNITS = max(
    4,
    int(os.environ.get("LONGFORM_REVIEW_BOUNDARY_MAX_UNITS", "24")),
)
LONGFORM_SCENE_SCAN_MAX_SECONDS = max(0.0, float(os.environ.get("LONGFORM_SCENE_SCAN_MAX_SECONDS", "1.5")))
LONGFORM_SCENE_CUT_THRESHOLD = max(0.0, float(os.environ.get("LONGFORM_SCENE_CUT_THRESHOLD", "18")))
LONGFORM_CANVAS_WIDTH = int(os.environ.get("LONGFORM_CANVAS_WIDTH", "1920"))
LONGFORM_CANVAS_HEIGHT = int(os.environ.get("LONGFORM_CANVAS_HEIGHT", "1080"))
GEMINI_LONGFORM_TIMEOUT_SECONDS = min(
    int(os.environ.get("GEMINI_LONGFORM_TIMEOUT_SECONDS", str(GEMINI_REQUEST_TIMEOUT_SECONDS))),
    GEMINI_MAX_TIMEOUT_SECONDS,
)
PHASE_RANGES = {
    "queued": (0.0, 2.0),
    "download": (2.0, 20.0),
    "transcribe": (20.0, 55.0),
    "analyze": (55.0, 78.0),
    "render": (78.0, 95.0),
    "finalize": (95.0, 100.0),
    "completed": (100.0, 100.0),
}

PHASE_ETA_ORDER = ["download", "transcribe", "analyze", "render", "finalize"]

# Cross-job history was dropped once because it stored transcribe as a ratio and
# analyze as absolute seconds in the same list, so a full render and a short-clip
# job produced incomparable numbers. Pinning one normalising unit per phase makes
# that history meaningful again: every phase is measured in the quantity it
# actually scales with.
PHASE_COST_UNITS = {
    "download": "per_source_second",
    "transcribe": "per_source_second",
    "analyze": "per_source_second_after_overhead",
    "render": "per_output_second",
    "finalize": "absolute",
}
# Seeds until the job has measured its own numbers (see .job_stats.json).
PHASE_COST_PRIORS = {
    "download": 0.03,
    "transcribe": 0.50,
    "analyze": 0.02,
    "render": 1.20,
    "finalize": 5.0,
}
# Fixed overhead every phase pays regardless of length (model load, API round
# trips, container mux), so a 30s video does not get a 1-second estimate.
# Device-specific seeds. GPU transcription (large-v3-turbo fp16) is roughly an
# order of magnitude faster than the CPU small model; its learned median
# replaces this estimate after the first jobs.
PHASE_COST_PRIORS_BY_VARIANT = {
    ("transcribe", "cuda"): 0.06,
}
PHASE_COST_FLOOR = {
    "download": 5.0,
    "transcribe": 15.0,
    "analyze": 30.0,
    "render": 10.0,
    "finalize": 2.0,
}
PHASE_FIXED_OVERHEAD = {
    "analyze": 30.0,
}
# The clip count is unknown until the analysis finishes; assume a typical result
# so the total ETA does not start out far too low.
ASSUMED_OUTPUT_SECONDS = 8 * 40.0
JOB_STATS_SAMPLE_LIMIT = 20
JOB_STATS_LOCK_TIMEOUT_SECONDS = 10.0
BLOCKING_OPERATION_STALL_SECONDS = int(os.environ.get("JOB_BLOCKING_STALL_SECONDS", "1800"))
YTDLP_PROBE_STALL_SECONDS = int(os.environ.get("JOB_YTDLP_PROBE_STALL_SECONDS", "600"))
YTDLP_REFUSAL_BACKOFF_SECONDS = int(os.environ.get("JOB_YTDLP_REFUSAL_BACKOFF_SECONDS", "20"))
MERGE_SECONDS_PER_SOURCE_SECOND = float(os.environ.get("JOB_MERGE_SECONDS_PER_SOURCE_SECOND", "0.015"))
MERGE_MIN_SECONDS = float(os.environ.get("JOB_MERGE_MIN_SECONDS", "30"))
MERGE_MAX_SECONDS = float(os.environ.get("JOB_MERGE_MAX_SECONDS", "900"))
MERGE_MIN_STALL_SECONDS = int(os.environ.get("JOB_MERGE_MIN_STALL_SECONDS", "240"))
MERGE_STALL_MULTIPLIER = float(os.environ.get("JOB_MERGE_STALL_MULTIPLIER", "4"))
JOB_STATS_PATH = os.environ.get("JOB_STATS_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "output", ".job_stats.json"
)


def _median(values):
    ordered = sorted(values)
    count = len(ordered)
    if not count:
        return None
    mid = count // 2
    return ordered[mid] if count % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def _load_job_stats() -> dict:
    """Measured phase costs of previous jobs, normalised per PHASE_COST_UNITS."""
    try:
        with open(JOB_STATS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@contextmanager
def _job_stats_file_lock(timeout_seconds=JOB_STATS_LOCK_TIMEOUT_SECONDS):
    """Cross-process lock for the shared learned-ETA history.

    Workers are separate Python processes, so a threading lock cannot protect
    their common JSON file. The kernel's advisory lock (msvcrt.locking/flock)
    is held on a persistent sidecar file: only one holder can ever exist, and
    the OS releases the lock the moment its holder dies, so no stale-lock
    heuristics are needed. The sidecar is deliberately never deleted —
    unlinking a locked path would let the next process lock a fresh file
    while the previous holder still owns the old one.
    """
    lock_path = f"{JOB_STATS_PATH}.lock"
    os.makedirs(os.path.dirname(JOB_STATS_PATH) or ".", exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    acquired = False
    try:
        while not acquired:
            try:
                acquired = advisory_lock.try_lock(descriptor)
            except OSError:
                acquired = False         # keep the old policy: retry until the deadline
            if not acquired:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for the job-stats lock")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            advisory_lock.unlock(descriptor)
        os.close(descriptor)


def _append_job_stat_samples(samples: dict) -> dict:
    """Merge measured cost samples into the shared history and persist it.

    ``samples`` maps phase -> {unit: [values]}. The re-read happens while the
    inter-process lock is held so concurrent completions (or a calibration
    run) cannot lose one another's samples. Returns the stored stats.
    """
    with _job_stats_file_lock():
        stats = _load_job_stats()
        for phase, units in samples.items():
            for unit, values in units.items():
                bucket = stats.setdefault(phase, {}).setdefault(unit, [])
                bucket.extend(round(float(value), 4) for value in values)
                del bucket[:-JOB_STATS_SAMPLE_LIMIT]
        tmp_path = (
            f"{JOB_STATS_PATH}.{os.getpid()}.{threading.get_ident()}."
            f"{time.time_ns()}.tmp"
        )
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(stats, f)
            os.replace(tmp_path, JOB_STATS_PATH)
        finally:
            try:
                os.remove(tmp_path)
            except FileNotFoundError:
                pass
    return stats


def _estimated_merge_seconds(video_duration) -> float:
    """Conservative stream-copy estimate used while yt-dlp is muxing."""
    try:
        duration = max(0.0, float(video_duration or 0.0))
    except (TypeError, ValueError):
        duration = 0.0
    estimate = MERGE_MIN_SECONDS + duration * MERGE_SECONDS_PER_SOURCE_SECOND
    return max(MERGE_MIN_SECONDS, min(MERGE_MAX_SECONDS, estimate))


class JobReporter:
    def __init__(self, job_id: Optional[str] = None):
        self.job_id = job_id
        self.started_at = time.time()
        self.phase = "queued"
        self.phase_label = "Queued"
        self.phase_started_at = self.started_at
        # Start of the measured pace in the running phase; a restarted phase
        # (GPU transcription falling back to the CPU) moves it, the recorded
        # phase duration keeps the full time.
        self.phase_pace_started_at = self.started_at
        self.phase_progress_percent = 0.0
        self.progress_percent = 0.0
        self.last_heartbeat_at = 0.0
        self.video_duration = None
        self.output_seconds = None
        self.phase_durations = {}
        # Per-phase cost history variant, e.g. {"transcribe": "cuda"}. "cpu"
        # or no entry keeps the legacy history key.
        self.phase_cost_variant = {}
        self.job_stats = _load_job_stats()
        self.last_work_activity_at = self.started_at
        self.operation_name = None
        self.operation_deadline_at = None
        self.operation_expected_end_at = None
        self.operation_timeout_seconds = None
        self._state_lock = threading.RLock()

    def _overall_progress(self, phase: Optional[str] = None, phase_progress_percent: Optional[float] = None) -> float:
        current_phase = phase or self.phase
        phase_percent = self.phase_progress_percent if phase_progress_percent is None else phase_progress_percent
        start, end = PHASE_RANGES.get(current_phase, (self.progress_percent, self.progress_percent))
        phase_percent = max(0.0, min(100.0, float(phase_percent)))
        if end <= start:
            return max(0.0, min(100.0, end))
        return round(start + ((end - start) * (phase_percent / 100.0)), 2)

    def set_output_seconds(self, seconds):
        """Total seconds of rendered output — the unit the render phase scales with."""
        try:
            value = float(seconds)
        except (TypeError, ValueError):
            return
        if value > 0:
            self.output_seconds = value

    def _stats_unit(self, phase: str):
        """(base unit, history key) for a phase; device variants get their own key."""
        unit = PHASE_COST_UNITS.get(phase)
        variant = (getattr(self, "phase_cost_variant", None) or {}).get(phase)
        if unit is None or not variant or variant == "cpu":
            return unit, unit
        return unit, f"{unit}@{variant}"

    def _phase_cost_prior(self, phase: str) -> Optional[float]:
        """Expected total seconds for a phase, from learned medians when available."""
        unit, stats_unit = self._stats_unit(phase)
        if unit is None:
            return None
        samples = [
            value for value in (self.job_stats.get(phase) or {}).get(stats_unit) or []
            if isinstance(value, (int, float)) and value >= 0
        ]
        rate = _median(samples)
        if rate is None:
            variant = (getattr(self, "phase_cost_variant", None) or {}).get(phase)
            rate = PHASE_COST_PRIORS_BY_VARIANT.get((phase, variant), PHASE_COST_PRIORS[phase])
        floor = PHASE_COST_FLOOR.get(phase, 0.0)
        if unit == "absolute":
            return max(floor, float(rate))
        if unit in {"per_source_second", "per_source_second_after_overhead"}:
            if not self.video_duration:
                return None
            if unit == "per_source_second_after_overhead":
                fixed = PHASE_FIXED_OVERHEAD.get(phase, floor)
                return max(floor, float(fixed) + float(rate) * self.video_duration)
            return max(floor, float(rate) * self.video_duration)
        return max(floor, float(rate) * (self.output_seconds or ASSUMED_OUTPUT_SECONDS))

    def _estimate_phase_remaining(self) -> Optional[float]:
        """Remaining seconds of the running phase.

        Blends the prior with this job's measured pace, weighted by how far the
        phase has come. Early on the prior carries the estimate, later the
        measurement does. A number is therefore available immediately instead of
        showing "calculating" for the first two minutes of every phase, and it
        does not jump when the measurement takes over.
        """
        if self.phase not in PHASE_ETA_ORDER:
            return None
        percent = max(0.0, min(100.0, self.phase_progress_percent))
        now = time.time()
        in_phase = max(0.0, now - getattr(self, "phase_pace_started_at", self.phase_started_at))

        with self._state_lock:
            operation_expected_end_at = self.operation_expected_end_at
        if operation_expected_end_at is not None:
            return max(0.0, operation_expected_end_at - now)

        measured = None
        if percent >= 1.0 and in_phase >= 3.0:
            measured = max(0.0, (in_phase * 100.0 / percent) - in_phase)

        prior_total = self._phase_cost_prior(self.phase)
        prior_remaining = None
        if prior_total is not None:
            prior_remaining = max(0.0, prior_total * (1.0 - percent / 100.0))

        if measured is None:
            return prior_remaining
        if prior_remaining is None:
            return measured
        weight = percent / 100.0
        return (weight * measured) + ((1.0 - weight) * prior_remaining)

    def _estimate_total_remaining(self, phase_remaining: Optional[float]) -> Optional[float]:
        """Remaining seconds of the whole job: current phase plus every phase left."""
        if phase_remaining is None or self.phase not in PHASE_ETA_ORDER:
            return None
        total = float(phase_remaining)
        for phase in PHASE_ETA_ORDER[PHASE_ETA_ORDER.index(self.phase) + 1:]:
            prior = self._phase_cost_prior(phase)
            if prior is None:
                return None
            total += prior
        return total

    def _record_job_stats(self):
        """Persist this job's measured phase costs for future estimates."""
        if not self.phase_durations:
            return
        samples = {}
        for phase, seconds in self.phase_durations.items():
            if phase in getattr(self, "stats_excluded_phases", ()):
                continue
            unit, stats_unit = self._stats_unit(phase)
            if unit is None or not seconds or seconds < 1.0:
                continue
            if unit in {"per_source_second", "per_source_second_after_overhead"}:
                if not self.video_duration:
                    continue
                measured_seconds = float(seconds)
                if unit == "per_source_second_after_overhead":
                    measured_seconds = max(
                        0.0,
                        measured_seconds - PHASE_FIXED_OVERHEAD.get(phase, 0.0),
                    )
                value = measured_seconds / self.video_duration
            elif unit == "per_output_second":
                if not self.output_seconds:
                    continue
                value = seconds / self.output_seconds
            else:
                value = seconds
            samples.setdefault(phase, {}).setdefault(stats_unit, []).append(value)
        if not samples:
            return
        try:
            self.job_stats = _append_job_stat_samples(samples)
        except Exception as e:
            print(f"⚠️ Could not persist phase stats: {e!r}", file=sys.stderr)

    def _mark_work_activity(self, now=None):
        now = float(now or time.time())
        with self._state_lock:
            self.last_work_activity_at = now
            if self.operation_timeout_seconds:
                self.operation_deadline_at = now + self.operation_timeout_seconds

    def begin_operation(self, name: str, *, timeout_seconds: float,
                        expected_seconds: Optional[float] = None,
                        message: Optional[str] = None, **extra):
        """Declare a blocking operation so keepalives cannot hide its freeze."""
        now = time.time()
        timeout_seconds = max(1.0, float(timeout_seconds))
        with self._state_lock:
            self.operation_name = str(name)
            self.operation_timeout_seconds = timeout_seconds
            self.operation_deadline_at = now + timeout_seconds
            self.operation_expected_end_at = (
                now + max(0.0, float(expected_seconds))
                if expected_seconds is not None else None
            )
            self.last_work_activity_at = now
        self.heartbeat(message or f"Starting {name}.", force=True, **extra)

    def finish_operation(self, *, message: Optional[str] = None, **extra):
        with self._state_lock:
            previous_name = self.operation_name
            self.operation_name = None
            self.operation_timeout_seconds = None
            self.operation_deadline_at = None
            self.operation_expected_end_at = None
            self.last_work_activity_at = time.time()
        self.heartbeat(
            message or (f"Finished {previous_name}." if previous_name else "Blocking operation finished."),
            force=True,
            **extra,
        )

    @contextmanager
    def operation(self, name: str, *, timeout_seconds: float,
                  expected_seconds: Optional[float] = None,
                  message: Optional[str] = None, **extra):
        # Blocking operations may contain smaller independently bounded work.
        # Preserve the parent so completing a child both restores its watchdog
        # and counts as real progress for the parent's activity deadline.
        with self._state_lock:
            parent_operation = (
                self.operation_name,
                self.operation_timeout_seconds,
                self.operation_expected_end_at,
            )
        self.begin_operation(
            name,
            timeout_seconds=timeout_seconds,
            expected_seconds=expected_seconds,
            message=message,
            **extra,
        )
        try:
            yield
        finally:
            parent_name, parent_timeout_seconds, parent_expected_end_at = parent_operation
            if parent_name is None or parent_timeout_seconds is None:
                self.finish_operation(**extra)
            else:
                now = time.time()
                with self._state_lock:
                    finished_name = self.operation_name
                    self.operation_name = parent_name
                    self.operation_timeout_seconds = parent_timeout_seconds
                    self.operation_deadline_at = now + parent_timeout_seconds
                    self.operation_expected_end_at = parent_expected_end_at
                    self.last_work_activity_at = now
                self.heartbeat(
                    f"Finished {finished_name}; resumed {parent_name}.",
                    force=True,
                    **extra,
                )

    def emit(self, event_type: str, message: Optional[str] = None, **extra):
        if event_type in {"phase", "progress", "resume", "artifact"}:
            self._mark_work_activity()
        if extra.get("video_duration_seconds"):
            self.video_duration = float(extra["video_duration_seconds"])
        with self._state_lock:
            operation_payload = {
                "work_activity_at": self.last_work_activity_at,
                "operation_name": self.operation_name,
                "operation_deadline_at": self.operation_deadline_at,
            }
        payload = {
            "type": event_type,
            "timestamp": time.time(),
            "job_id": self.job_id,
            "phase": extra.pop("phase", self.phase),
            "phase_label": extra.pop("phase_label", self.phase_label),
            "phase_progress_percent": extra.pop("phase_progress_percent", self.phase_progress_percent),
            "progress_percent": extra.pop("progress_percent", self.progress_percent),
            **operation_payload,
        }
        phase_eta_seconds = extra.pop("phase_eta_seconds", None)
        # Backward-compatible input for callers that supplied yt-dlp's live
        # ETA before phase_eta_seconds existed.
        if phase_eta_seconds is None:
            phase_eta_seconds = extra.pop("eta_seconds", None)
        else:
            extra.pop("eta_seconds", None)
        caller_eta_is_estimated = bool(extra.pop("eta_is_estimated", False))
        # A caller-supplied ETA is normally measured (for example yt-dlp's
        # byte-rate ETA), unless it explicitly includes a prior such as muxing.
        measured = phase_eta_seconds is not None and not caller_eta_is_estimated
        if event_type == "summary" and extra.get("status") == "completed":
            phase_eta_seconds = 0
            total_eta_seconds = 0
            eta_state = "done"
        else:
            if phase_eta_seconds is None:
                estimate = self._estimate_phase_remaining()
                phase_eta_seconds = None if estimate is None else max(0, int(round(estimate)))
                # Past the halfway mark the blend is dominated by this job's own
                # measurement, so the value stops being a guess.
                measured = self.phase_progress_percent >= 50.0
            total_estimate = self._estimate_total_remaining(phase_eta_seconds)
            total_eta_seconds = None if total_estimate is None else max(0, int(round(total_estimate)))
            if phase_eta_seconds is None:
                eta_state = "calculating"
            else:
                eta_state = "live" if measured else "estimated"
        payload["phase_eta_seconds"] = phase_eta_seconds
        payload["total_eta_seconds"] = total_eta_seconds
        payload["eta_state"] = eta_state
        # Keep the legacy field populated for older clients.  New clients use
        # phase_eta_seconds and its explicit phase-only label.
        payload["eta_seconds"] = phase_eta_seconds
        if message:
            payload["message"] = message
        payload.update(extra)
        # Leading newline: yt-dlp writes \r-progress into the same stdout, and
        # an event glued behind such a fragment would not be recognized by the
        # server — its heartbeat would be lost and the stall monitor could
        # kill a healthy download.
        print(f"\n{EVENT_PREFIX}{json.dumps(payload, ensure_ascii=False)}", flush=True)

    def set_phase(self, phase: str, label: str, *, message: Optional[str] = None, phase_progress_percent: float = 0.0, **extra):
        # Record the finished phase for the exact completion breakdown.
        if self.phase in PHASE_ETA_ORDER:
            duration = time.time() - self.phase_started_at
            self.phase_durations[self.phase] = duration
        self.phase = phase
        self.phase_label = label
        self.phase_started_at = time.time()
        self.phase_pace_started_at = self.phase_started_at
        with self._state_lock:
            self.operation_name = None
            self.operation_timeout_seconds = None
            self.operation_deadline_at = None
            self.operation_expected_end_at = None
        self.phase_progress_percent = phase_progress_percent
        self.progress_percent = self._overall_progress(phase=phase, phase_progress_percent=phase_progress_percent)
        self.emit(
            "phase",
            message or label,
            phase=phase,
            phase_label=label,
            phase_progress_percent=phase_progress_percent,
            progress_percent=self.progress_percent,
            phase_durations_seconds={
                key: round(value, 3) for key, value in self.phase_durations.items()
            },
            **extra,
        )

    def restart_phase_pace(self):
        """The running phase starts over (e.g. on another device): measure its pace from now."""
        self.phase_pace_started_at = time.time()

    def progress(self, phase_progress_percent: float, *, message: Optional[str] = None, important: bool = False, **extra):
        self.phase_progress_percent = max(0.0, min(100.0, float(phase_progress_percent)))
        self.progress_percent = self._overall_progress(phase_progress_percent=self.phase_progress_percent)
        self.emit(
            "progress",
            message,
            phase_progress_percent=self.phase_progress_percent,
            progress_percent=self.progress_percent,
            important=important,
            **extra,
        )

    def heartbeat(self, message: Optional[str] = None, *, force: bool = False,
                  counts_as_work: bool = False, **extra):
        # message stays positional-friendly on purpose: a keyword-only signature
        # here silently broke the keepalive thread for months (TypeError eaten by
        # a bare except), and every long blocking step was then flagged as stalled.
        now = time.time()
        if counts_as_work:
            # Byte-level progress (e.g. an unknown-size download) is real work
            # even though it cannot be expressed as a percentage. Refresh the
            # operation deadline before the throttle check so the next emitted
            # event always carries the extended deadline. Plain keepalives must
            # never pass this flag — a genuinely frozen operation still expires.
            self._mark_work_activity(now)
        with self._state_lock:
            if not force and now - self.last_heartbeat_at < HEARTBEAT_INTERVAL_SECONDS:
                return
            self.last_heartbeat_at = now
        self.emit("heartbeat", message, **extra)

    def warning(self, message: str, **extra):
        self.emit("warning", message, important=True, **extra)

    def error(self, message: str, *, resumable: bool = True, **extra):
        self.emit("error", message, important=True, resumable=resumable, **extra)

    def artifact(self, kind: str, path: str, *, message: Optional[str] = None, important: bool = True, **extra):
        self.emit(
            "artifact",
            message or f"Saved {kind} to {path}",
            important=important,
            artifact={"kind": kind, "path": path},
            **extra,
        )

    def summary(self, status: str, message: str, *, resumable: bool = False, **extra):
        if status == "completed":
            # Close the final phase so the server can persist an exact phase
            # breakdown alongside its independently validated wall-clock end.
            if self.phase in PHASE_ETA_ORDER:
                self.phase_durations[self.phase] = time.time() - self.phase_started_at
            self._record_job_stats()
        phase = "completed" if status == "completed" else self.phase
        progress_percent = 100.0 if status == "completed" else self.progress_percent
        self.emit(
            "summary",
            message,
            status=status,
            phase=phase,
            phase_label=self.phase_label if status != "completed" else "Completed",
            progress_percent=progress_percent,
            phase_progress_percent=100.0 if status == "completed" else self.phase_progress_percent,
            resumable=resumable,
            worker_duration_seconds=round(time.time() - self.started_at, 3),
            phase_durations_seconds={
                key: round(value, 3) for key, value in self.phase_durations.items()
            },
            **extra,
        )


JOB_REPORTER = JobReporter()


def set_job_reporter(reporter: JobReporter):
    global JOB_REPORTER
    JOB_REPORTER = reporter


def _start_keepalive(interval_seconds=15):
    """Emit a heartbeat every few seconds regardless of pipeline progress.

    Whisper/FFmpeg/yt-dlp's merge can crunch for minutes without emitting an
    event; without this, the server's stall detector flags perfectly healthy
    jobs as stalled. With it, "stalled" means the process is truly frozen or
    asleep."""
    import threading

    def _beat():
        reported_failure = False
        while True:
            time.sleep(interval_seconds)
            try:
                JOB_REPORTER.heartbeat("Worker alive.")
            except Exception as e:
                # Never swallow this silently again: a broken keepalive looks
                # exactly like a frozen worker and gets the job killed.
                if not reported_failure:
                    reported_failure = True
                    print(f"⚠️ Keepalive heartbeat failed: {e!r}", file=sys.stderr, flush=True)

    threading.Thread(target=_beat, daemon=True, name="keepalive").start()


def _prevent_windows_sleep():
    """Keep Windows awake while a job runs.

    Lid-close / idle standby freezes the worker mid-transcription and the job
    looks hung for hours. The execution-state flag clears automatically when
    the process exits, so no cleanup is needed. The display may still turn off."""
    if sys.platform != 'win32':
        return
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        print("🔒 Standby disabled while this job is running (display may still turn off).")
    except Exception as e:
        print(f"⚠️ Could not disable standby: {e}")

def _save_json_file(path, payload):
    # Write a sibling file and swap it in. Writing in place left truncated JSON
    # when the worker was killed mid-write (stall kill, cancel), and that broke
    # every later resume of the job.
    # The temp name must not grow with the target: ext4 allows 255 bytes per
    # name, and a 100-character Cyrillic title already uses ~200 of them.
    tmp_path = os.path.join(os.path.dirname(path), f".{os.urandom(8).hex()}.tmp")
    try:
        with open(tmp_path, 'x', encoding='utf-8') as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                # Windows refuses the swap while another process reads the
                # file; the API polls the metadata every 2 s, and a read is short.
                if attempt == 4:
                    raise
                time.sleep(0.2)
    finally:
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass


def _load_json_file(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def _save_text_file(path, text):
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text or "")


def _extract_words_for_analysis(transcript_result):
    # Rounded to 2 decimals: full float precision only wastes prompt tokens.
    words = []
    for segment in transcript_result.get('segments', []):
        for word in segment.get('words', []):
            words.append({
                'w': word.get('word', ''),
                's': round(float(word.get('start', 0)), 2),
                'e': round(float(word.get('end', 0)), 2),
            })
    return words


def _build_analysis_input_payload(transcript_result, video_duration, source_url=None, input_video=None):
    return {
        "schema_version": 1,
        "source_url": source_url,
        "input_video": input_video,
        "video_duration": round(float(video_duration), 3),
        "transcript": transcript_result,
    }


def _save_json_checkpoint(output_dir, video_title, suffix, payload):
    path = os.path.join(output_dir, f"{video_title}_{suffix}.json")
    _save_json_file(path, payload)
    JOB_REPORTER.artifact(suffix, path)
    return path


def _extract_text_for_range(transcript_result, start, end):
    parts = []
    for segment in transcript_result.get("segments", []):
        seg_start = float(segment.get("start", 0))
        seg_end = float(segment.get("end", 0))
        if seg_end <= start or seg_start >= end:
            continue
        text = str(segment.get("text") or "").strip()
        if text:
            parts.append(text)
    return " ".join(parts).strip()


def _extract_words_for_range(words, start, end):
    extracted = []
    for word in words:
        word_start = float(word.get("s", 0))
        word_end = float(word.get("e", 0))
        if word_end <= start or word_start >= end:
            continue
        extracted.append(word)
    return extracted


def _build_transcript_windows(transcript_result, video_duration, window_seconds=GEMINI_WINDOW_SECONDS, overlap_seconds=GEMINI_WINDOW_OVERLAP_SECONDS):
    # Segment-aligned windowing lives in clip_selection so it stays unit-testable.
    return build_transcript_windows(transcript_result, video_duration, window_seconds, overlap_seconds)


def _iter_batches(items, batch_size):
    for index in range(0, len(items), batch_size):
        yield index // batch_size, items[index:index + batch_size]


def _merge_cost_analyses(cost_analyses):
    numeric_fields = (
        "input_tokens",
        "output_tokens",
        "thinking_tokens",
        "input_cost",
        "output_cost",
        "total_cost",
    )

    def valid_cost(cost):
        if not isinstance(cost, dict) or not cost:
            return False
        for field in numeric_fields:
            if field not in cost:
                continue
            value = cost[field]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or value < 0
            ):
                return False
        return True

    valid = [cost for cost in cost_analyses if valid_cost(cost)]
    if not valid:
        return None
    return {
        "input_tokens": sum(cost.get("input_tokens", 0) for cost in valid),
        "output_tokens": sum(cost.get("output_tokens", 0) for cost in valid),
        "thinking_tokens": sum(cost.get("thinking_tokens", 0) for cost in valid),
        "input_cost": sum(cost.get("input_cost", 0.0) for cost in valid),
        "output_cost": sum(cost.get("output_cost", 0.0) for cost in valid),
        "total_cost": sum(cost.get("total_cost", 0.0) for cost in valid),
        "model": valid[-1].get("model", GEMINI_ANALYSIS_MODEL),
        "price_estimated": any(cost.get("price_estimated") for cost in valid),
    }


def _normalize_scored_windows(payload, video_duration):
    if not isinstance(payload, dict):
        raise ValueError("Scoring payload was not a JSON object.")
    windows = payload.get("windows")
    if not isinstance(windows, list):
        raise ValueError("Scoring payload did not contain a valid 'windows' array.")
    normalized = []
    for item in windows:
        if not isinstance(item, dict):
            continue
        try:
            start = round(max(0.0, float(item["start"])), 3)
            end = round(min(float(video_duration), float(item["end"])), 3)
            score = int(item.get("score", 0))
        except (KeyError, TypeError, ValueError):
            continue
        if end <= start:
            continue
        normalized.append({
            "id": str(item.get("id") or ""),
            "start": start,
            "end": end,
            "score": max(0, min(100, score)),
            "reason": str(item.get("reason") or "").strip(),
        })
    return normalized


def _align_scores_to_input_windows(scored_windows, input_windows):
    """Keep one score per known input id and restore authoritative boundaries."""
    expected = {
        str(window.get("id")): window
        for window in input_windows
        if str(window.get("id") or "")
    }
    by_id = {}
    for item in sorted(scored_windows, key=lambda candidate: candidate.get("score", 0), reverse=True):
        window_id = str(item.get("id") or "")
        if window_id in expected and window_id not in by_id:
            by_id[window_id] = item

    aligned = []
    missing = []
    for window in input_windows:
        window_id = str(window.get("id") or "")
        score = by_id.get(window_id)
        if score is None:
            missing.append(window)
            continue
        aligned.append({
            **score,
            "id": window_id,
            "start": round(float(window.get("start", 0.0)), 3),
            "end": round(float(window.get("end", 0.0)), 3),
        })
    return aligned, missing


class GeminiWorkerError(RuntimeError):
    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result if isinstance(result, dict) else {}
        self.error_type = str(self.result.get("error_type") or "worker_error")


def _call_gemini_worker(
    mode, payload, *, output_dir, video_title, strategy, batch_index,
    total_batches, attempt, timeout_seconds=GEMINI_REQUEST_TIMEOUT_SECONDS,
    artifact_suffix=None,
):
    request_timeout = max(1.0, float(timeout_seconds))
    request_name = (
        f"Gemini {mode} batch {batch_index + 1}/{total_batches} "
        f"attempt {attempt}"
    )
    with JOB_REPORTER.operation(
        request_name,
        timeout_seconds=request_timeout + GEMINI_REQUEST_WATCHDOG_GRACE_SECONDS,
        message=f"Starting {request_name}.",
        category="gemini",
        attempt=attempt,
        batch_index=batch_index + 1,
        total_batches=total_batches,
    ):
        return _run_gemini_worker(
            mode,
            payload,
            output_dir=output_dir,
            video_title=video_title,
            strategy=strategy,
            batch_index=batch_index,
            total_batches=total_batches,
            attempt=attempt,
            timeout_seconds=request_timeout,
            artifact_suffix=artifact_suffix,
        )


def _run_gemini_worker(
    mode, payload, *, output_dir, video_title, strategy, batch_index,
    total_batches, attempt, timeout_seconds, artifact_suffix=None,
):
    suffix = f"_{sanitize_filename(str(artifact_suffix))}" if artifact_suffix else ""
    artifact_stem = f"{video_title}_{mode}_batch_{batch_index + 1}{suffix}_attempt_{attempt}"
    request_path = os.path.join(output_dir, f"{artifact_stem}.request.json")
    response_path = os.path.join(output_dir, f"{artifact_stem}.response.json")
    if os.path.exists(response_path):
        os.remove(response_path)
    _save_json_file(request_path, payload)

    worker_cmd = [
        sys.executable,
        "-u",
        GEMINI_WORKER_SCRIPT,
        "--mode",
        mode,
        "--input",
        request_path,
        "--output",
        response_path,
        "--strategy",
        strategy,
        "--model",
        GEMINI_ANALYSIS_MODEL,
    ]

    process = subprocess.Popen(worker_cmd)
    start_time = time.time()
    slow_warning_emitted = False

    try:
        while process.poll() is None:
            elapsed = time.time() - start_time
            if not slow_warning_emitted and elapsed >= GEMINI_SLOW_WARNING_SECONDS:
                JOB_REPORTER.emit(
                    "slow",
                    f"Gemini request is taking longer than expected ({int(elapsed)}s).",
                    important=True,
                    category="gemini",
                    attempt=attempt,
                    batch_index=batch_index + 1,
                    total_batches=total_batches,
                )
                slow_warning_emitted = True
            JOB_REPORTER.heartbeat(
                message=f"Gemini {mode} batch {batch_index + 1}/{total_batches} is still running...",
                category="gemini",
                attempt=attempt,
                batch_index=batch_index + 1,
                total_batches=total_batches,
            )
            if elapsed >= timeout_seconds:
                raise TimeoutError(
                    f"Gemini {mode} batch {batch_index + 1}/{total_batches} exceeded the timeout of {timeout_seconds}s."
                )
            time.sleep(1)
    finally:
        # On timeout/exception, don't leave the Gemini worker subprocess orphaned.
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

    worker_result = None
    if os.path.exists(response_path):
        try:
            with open(response_path, "r", encoding="utf-8") as f:
                worker_result = json.load(f)
        except Exception:
            worker_result = None
    if process.returncode != 0:
        detail = (worker_result or {}).get("error")
        error_type = (worker_result or {}).get("error_type")
        reason = f" ({error_type}: {detail})" if error_type or detail else ""
        raise GeminiWorkerError(
            f"Gemini worker failed for {mode} batch {batch_index + 1}/{total_batches} "
            f"with exit code {process.returncode}{reason}.",
            worker_result,
        )
    if worker_result is None:
        raise GeminiWorkerError(
            f"Gemini worker did not produce a readable response file for {mode} "
            f"batch {batch_index + 1}/{total_batches}.",
        )
    return worker_result


def _selection_limits(video_duration):
    """Keep normal jobs unchanged; inspect a wider pool only for 2h+ sources."""
    return selection_limits(
        video_duration,
        normal_shortlist=GEMINI_SHORTLIST_LIMIT,
        long_shortlist=GEMINI_LONG_SHORTLIST_LIMIT,
        long_video_seconds=GEMINI_LONG_VIDEO_SECONDS,
        max_clips=GEMINI_MAX_CLIPS,
    )


def _normalize_shorts_payload(payload, video_duration, words=None, max_clips=None, *,
                              search=None, detail_windows=None):
    if isinstance(payload, BaseModel):
        payload = payload.model_dump()

    if not isinstance(payload, dict):
        raise ValueError("Gemini response was not a JSON object.")

    shorts = payload.get("shorts")
    if not isinstance(shorts, list):
        raise ValueError("Gemini response did not contain a valid 'shorts' array.")

    normalized_shorts = []
    seen_ranges = set()
    max_end = round(float(video_duration), 3)

    for clip in shorts:
        if not isinstance(clip, dict):
            continue

        try:
            a, b = float(clip["start"]), float(clip["end"])
            if not (math.isfinite(a) and math.isfinite(b)):
                continue
            start = round(max(0.0, a), 3)
            end = round(min(max_end, b), 3)
        except (KeyError, TypeError, ValueError):
            continue

        if end <= start:
            continue

        duration = round(end - start, 3)
        if duration > 60.0:
            end = round(min(max_end, start + 60.0), 3)
            duration = round(end - start, 3)

        if duration < 15.0:
            extended_end = round(min(max_end, start + 15.0), 3)
            if round(extended_end - start, 3) >= 15.0:
                end = extended_end
                duration = round(end - start, 3)

        if duration < 15.0 or duration > 60.0:
            continue

        # Snap onto word boundaries + surrounding silence: the LLM's second
        # guesses are approximate, the Whisper timestamps are ground truth.
        if words and search is None:
            start, end = snap_clip_to_words(start, end, words, max_end)
            duration = round(end - start, 3)

        # A derived batch checks the supplied window ID before reserving
        # a source range. A wrong ID must not suppress a valid later match.
        if search is None:
            clip_key = (start, end)
            if clip_key in seen_ranges:
                continue
            seen_ranges.add(clip_key)

        normalized_shorts.append({
            "start": start,
            "end": end,
            "video_description_for_tiktok": str(clip.get("video_description_for_tiktok") or "").strip() or "AI-selected highlight clip.",
            "video_description_for_instagram": str(clip.get("video_description_for_instagram") or "").strip() or "AI-selected highlight clip.",
            "video_title_for_youtube_short": str(clip.get("video_title_for_youtube_short") or "").strip()[:100] or "AI-selected highlight",
            "viral_hook_text": str(clip.get("viral_hook_text") or "").strip()[:120] or "Watch this",
            "source_window_id": str(clip.get("source_window_id") or "").strip() or None,
            "predicted_score": int(clip.get("predicted_score", 0) or 0),
        })

    if not normalized_shorts:
        raise ValueError("Gemini did not return any valid clips after validation.")

    clip_limit = max(1, int(max_clips if max_clips is not None else GEMINI_MAX_CLIPS))
    if search is not None:
        return {"shorts": search.select(normalized_shorts, detail_windows, words, max_end, clip_limit)}
    return {"shorts": choose_distinct_clips(normalized_shorts, max_clips=clip_limit)}


def _build_fallback_metadata(
    video_title,
    transcript,
    duration,
    output_filename,
    analysis_error,
    attempts,
    cost_analysis=None,
    video_type="shorts",
):
    title = video_title.replace("_", " ").strip() or "Fallback video"

    metadata = {
        "schema_version": 1,
        "processing_mode": "full_video_fallback",
        "video_type": video_type,
        "analysis_status": "fallback",
        "analysis_error": analysis_error,
        "analysis_attempts": attempts,
        "transcript": transcript,
        "shorts": [
            {
                "start": 0.0,
                "end": round(float(duration), 3),
                "video_description_for_tiktok": "Automatic full-video fallback because AI clip detection failed.",
                "video_description_for_instagram": "Automatic full-video fallback because AI clip detection failed.",
                "video_title_for_youtube_short": title[:100],
                "viral_hook_text": "Automatic fallback",
                "output_filename": os.path.basename(output_filename),
            }
        ],
    }

    if cost_analysis:
        metadata["cost_analysis"] = cost_analysis

    return metadata

# Load the YOLO model once (Keep for backup or scene analysis if needed)
model = YOLO('yolov8n.pt')

# --- MediaPipe Setup (Tasks API for mediapipe >= 0.10.21) ---
# Auto-download the face detection model if not present
_FACE_MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'blaze_face_short_range.tflite')
if not os.path.exists(_FACE_MODEL_PATH):
    print("📥 Downloading MediaPipe face detection model...")
    import urllib.request
    # Temp file + rename, with a timeout: an interrupted download (or two
    # workers starting at once) used to leave a truncated model behind, and
    # every later import of this module failed on it.
    _face_model_tmp = f"{_FACE_MODEL_PATH}.{os.getpid()}.tmp"
    try:
        with urllib.request.urlopen(
            'https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/latest/blaze_face_short_range.tflite',
            timeout=60,
        ) as _response, open(_face_model_tmp, 'wb') as _model_file:
            shutil.copyfileobj(_response, _model_file)
        try:
            os.replace(_face_model_tmp, _FACE_MODEL_PATH)
        except PermissionError:
            # Windows: a parallel worker already placed and opened the model.
            if not os.path.exists(_FACE_MODEL_PATH):
                raise
    finally:
        if os.path.exists(_face_model_tmp):
            os.remove(_face_model_tmp)
    print("✅ Model downloaded.")

_face_detector_options = mp_vision.FaceDetectorOptions(
    base_options=mp_python.BaseOptions(model_asset_path=_FACE_MODEL_PATH),
    running_mode=mp_vision.RunningMode.IMAGE,
    min_detection_confidence=0.5
)
face_detector = mp_vision.FaceDetector.create_from_options(_face_detector_options)

class SmoothedCameraman:
    """
    Handles smooth camera movement.
    Simplified Logic: "Heavy Tripod"
    Only moves if the subject leaves the center safe zone.
    Moves slowly and linearly.
    """
    def __init__(self, output_width, output_height, video_width, video_height, aspect_ratio=ASPECT_RATIO):
        self.output_width = output_width
        self.output_height = output_height
        self.video_width = video_width
        self.video_height = video_height

        # Initial State
        self.current_center_x = video_width / 2
        self.target_center_x = video_width / 2
        self.current_center_y = video_height / 2
        self.target_center_y = video_height / 2

        # Calculate a crop that fits on BOTH axes. The previous implementation
        # always returned the full source height even when a narrow portrait
        # source required a shorter crop, which stretched portrait/square video.
        self.crop_width, self.crop_height = fit_even_output_dimensions(
            video_width, video_height, aspect_ratio,
        )
             
        # Safe Zone: 20% of the video width
        # As long as the target is within this zone relative to current center, DO NOT MOVE.
        self.safe_zone_radius = self.crop_width * 0.25
        self.safe_zone_radius_y = self.crop_height * 0.25

    def reset(self):
        """Return to a neutral crop before acquiring a target in a new shot."""
        self.current_center_x = self.video_width / 2
        self.target_center_x = self.video_width / 2
        self.current_center_y = self.video_height / 2
        self.target_center_y = self.video_height / 2

    def update_target(self, face_box):
        """
        Updates the target center based on detected face/person.
        """
        if face_box:
            x, y, w, h = face_box
            self.target_center_x = x + w / 2
            self.target_center_y = y + h / 2

    @staticmethod
    def _advance_axis(current, target, crop_span, safe_radius):
        diff = target - current
        if abs(diff) > crop_span * 0.6:
            return target
        if abs(diff) > safe_radius:
            direction = 1 if diff > 0 else -1
            next_value = current + direction * 3.0
            if (direction > 0 and next_value > target) or (direction < 0 and next_value < target):
                return target
            return next_value
        return current
    
    def get_crop_box(self, force_snap=False):
        """
        Returns the (x1, y1, x2, y2) for the current frame.
        """
        if force_snap:
            self.current_center_x = self.target_center_x
            self.current_center_y = self.target_center_y
        else:
            self.current_center_x = self._advance_axis(
                self.current_center_x, self.target_center_x,
                self.crop_width, self.safe_zone_radius,
            )
            self.current_center_y = self._advance_axis(
                self.current_center_y, self.target_center_y,
                self.crop_height, self.safe_zone_radius_y,
            )
                
        # Clamp center
        half_crop = self.crop_width / 2
        
        if self.current_center_x - half_crop < 0:
            self.current_center_x = half_crop
        if self.current_center_x + half_crop > self.video_width:
            self.current_center_x = self.video_width - half_crop

        half_crop_y = self.crop_height / 2
        if self.current_center_y - half_crop_y < 0:
            self.current_center_y = half_crop_y
        if self.current_center_y + half_crop_y > self.video_height:
            self.current_center_y = self.video_height - half_crop_y
            
        x1 = int(self.current_center_x - half_crop)
        x2 = int(self.current_center_x + half_crop)
        
        x1 = max(0, x1)
        x2 = min(self.video_width, x2)
        
        y1 = max(0, int(self.current_center_y - half_crop_y))
        y2 = min(self.video_height, y1 + self.crop_height)
        y1 = max(0, y2 - self.crop_height)
        
        return x1, y1, x2, y2

def detect_face_candidates(frame):
    """
    Returns list of all detected faces using MediaPipe Tasks FaceDetector.
    """
    height, width, _ = frame.shape
    rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb_frame)
    results = face_detector.detect(mp_image)
    
    candidates = []
    
    if not results.detections:
        return []
        
    for detection in results.detections:
        bbox = detection.bounding_box
        x = bbox.origin_x
        y = bbox.origin_y
        w = bbox.width
        h = bbox.height
        
        candidates.append({
            'box': [x, y, w, h],
            'score': w * h  # Area as score
        })
            
    return candidates

def detect_person_boxes(frame):
    """
    All YOLO person boxes as [x, y, w, h]. Full-body detection stays reliable
    on wide shots where the short-range face model misses distant or profile
    faces — this is the robust people-count signal for the layout decision.
    """
    results = model(frame, verbose=False, classes=[0])
    boxes = []
    for result in results or []:
        for box in result.boxes:
            try:
                conf = float(box.conf[0])
            except (TypeError, IndexError):
                conf = 1.0
            if conf < 0.5:
                continue
            x1, y1, x2, y2 = [int(i) for i in box.xyxy[0]]
            if x2 > x1 and y2 > y1:
                boxes.append([x1, y1, x2 - x1, y2 - y1])
    return boxes


def detect_person_yolo(frame):
    """
    Fallback: Detect largest person using YOLO when face detection fails.
    Returns [x, y, w, h] of the person's 'upper body' approximation.
    """
    # Use the globally loaded model
    results = model(frame, verbose=False, classes=[0]) # class 0 is person
    
    if not results:
        return None
        
    best_box = None
    max_area = 0
    
    for result in results:
        boxes = result.boxes
        for box in boxes:
            try:
                confidence = float(box.conf[0])
            except (TypeError, IndexError):
                confidence = 1.0
            if confidence < 0.5:
                continue
            x1, y1, x2, y2 = [int(i) for i in box.xyxy[0]]
            w = x2 - x1
            h = y2 - y1
            area = w * h
            
            if area > max_area:
                max_area = area
                # Focus on the top 40% of the person (head/chest) for framing
                # This approximates where the face is if we can't detect it directly
                face_h = int(h * 0.4)
                best_box = [x1, y1, w, face_h]
                
    return best_box

def _shrink_frame(image, width, height):
    """Shrink without aliasing at single-thread OpenCV speed.

    Below 2x, INTER_LINEAR matches INTER_AREA (measured PSNR 55-57 dB) at a
    quarter of the cost. From 2x on, a box filter at the whole factor (OpenCV's
    fast integer INTER_AREA path; the centred trim is under k pixels) removes
    the detail linear sampling would alias, then linear covers the rest.
    """
    src_h, src_w = image.shape[:2]
    factor = int(min(src_w / width, src_h / height))
    if factor >= 2:
        trim_h, trim_w = src_h // factor * factor, src_w // factor * factor
        y0, x0 = (src_h - trim_h) // 2, (src_w - trim_w) // 2
        image = cv2.resize(
            image[y0:y0 + trim_h, x0:x0 + trim_w], (trim_w // factor, trim_h // factor),
            interpolation=cv2.INTER_AREA,
        )
        if image.shape[:2] == (height, width):
            return image
    return cv2.resize(image, (int(width), int(height)), interpolation=cv2.INTER_LINEAR)


def _resize_frame(image, width, height):
    """Resample to (width, height): _shrink_frame when shrinking, the
    configured upscaler (bicubic by default) when enlarging, a contiguous
    pass-through when the size already matches."""
    src_h, src_w = image.shape[:2]
    name = resize_interpolation(src_w, src_h, width, height, SHORTS_UPSCALE_INTERPOLATION)
    if name is None:
        return np.ascontiguousarray(image)
    if name == "shrink":
        return _shrink_frame(image, width, height)
    return cv2.resize(
        image, (int(width), int(height)),
        interpolation=getattr(cv2, _CV2_INTERPOLATION_NAMES[name]),
    )


def _blurred_backdrop(frame, output_width, output_height, downscale):
    """Blurred 'cover' backdrop for a general shot.

    downscale <= 1 is the legacy full-size path. Otherwise the visible region
    is shrunk once to 1/downscale of the output, blurred with a matching
    sigma and scaled up: a blurred backdrop has no detail to lose, and the
    sharp foreground is untouched. The sigma follows the output height, so a
    1080x1920 short keeps the look a 1080 px tall clip always had.
    """
    orig_h, orig_w = frame.shape[:2]
    # Generic "cover" scaling works for landscape, portrait and square
    # sources without negative slices or distortion.
    scale = max(output_width / orig_w, output_height / orig_h)
    if downscale <= 1:
        bg_w = max(output_width, int(round(orig_w * scale)))
        bg_h = max(output_height, int(round(orig_h * scale)))
        bg_resized = cv2.resize(frame, (bg_w, bg_h))
        start_x = max(0, (bg_w - output_width) // 2)
        start_y = max(0, (bg_h - output_height) // 2)
        background = bg_resized[start_y:start_y + output_height, start_x:start_x + output_width]
        return cv2.GaussianBlur(background, (GENERAL_BLUR_KSIZE, GENERAL_BLUR_KSIZE), 0)
    crop_w = max(1, min(orig_w, int(round(output_width / scale))))
    crop_h = max(1, min(orig_h, int(round(output_height / scale))))
    x0, y0 = (orig_w - crop_w) // 2, (orig_h - crop_h) // 2
    small_w = max(2, output_width // downscale)
    small_h = max(2, output_height // downscale)
    small = _resize_frame(frame[y0:y0 + crop_h, x0:x0 + crop_w], small_w, small_h)
    sigma = GENERAL_BLUR_SIGMA * output_height / 1080.0 / downscale
    small = cv2.GaussianBlur(small, (0, 0), max(0.5, sigma))
    return cv2.resize(small, (output_width, output_height), interpolation=cv2.INTER_LINEAR)


def create_general_frame(frame, output_width, output_height, blur_downscale=None):
    """
    Creates a 'General Shot' frame: 
    - Background: Blurred zoom of original
    - Foreground: Original video scaled to fit width, centered vertically.
    """
    orig_h, orig_w = frame.shape[:2]
    downscale = REFRAME_BLUR_DOWNSCALE if blur_downscale is None else int(blur_downscale)

    # 1. Background (a new array, safe to draw into).
    final_frame = _blurred_backdrop(frame, output_width, output_height, downscale)
    
    # 2. Foreground: generic "contain" scaling preserves the whole source.
    scale = min(output_width / orig_w, output_height / orig_h)
    fg_w = max(1, min(output_width, int(round(orig_w * scale))))
    fg_h = max(1, min(output_height, int(round(orig_h * scale))))
    foreground = _resize_frame(frame, fg_w, fg_h)
    
    # 3. Overlay
    y_offset = (output_height - fg_h) // 2
    x_offset = (output_width - fg_w) // 2
    final_frame[y_offset:y_offset + fg_h, x_offset:x_offset + fg_w] = foreground
    
    return final_frame


def create_split_frame(frame, output_width, output_height, centers, stacked=True):
    """
    Opus-Clip style split layout for two-person shots: crop a window around
    each face and stack them (vertically for 9:16, side by side for 1:1).
    Both people stay large in frame — no blurred bars, nobody cropped out.
    """
    src_h, src_w = frame.shape[:2]
    windows = split_crop_windows(src_w, src_h, output_width, output_height, centers, stacked=stacked)

    if stacked:
        panel_w, panel_h = output_width, max(1, output_height // 2)
    else:
        panel_w, panel_h = max(1, output_width // 2), output_height

    panels = []
    for (x1, y1, x2, y2) in windows:
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            crop = frame
        panels.append(_resize_frame(crop, panel_w, panel_h))

    combined = cv2.vconcat(panels) if stacked else cv2.hconcat(panels)
    if combined.shape[0] != output_height or combined.shape[1] != output_width:
        # Odd output sizes leave a 1px remainder after halving — snap to size.
        combined = _resize_frame(combined, output_width, output_height)
    return combined


_WATERMARK_FONT_CANDIDATES = [
    "C:\\Windows\\Fonts\\arialbd.ttf",
    "C:\\Windows\\Fonts\\segoeuib.ttf",
    "/mnt/c/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
]


def _find_default_watermark_image():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(script_dir, "dashboard", "public", "logo-openshorts.png")
    return candidate if os.path.exists(candidate) else None


def _render_watermark_rgba(output_width):
    """Render the watermark as a PIL RGBA image, opacity already baked into
    the alpha channel. WATERMARK_TEXT wins; otherwise the configured/default
    logo PNG; otherwise a plain text fallback."""
    from PIL import Image as PILImage, ImageDraw, ImageFont

    wm_width = max(2, int(output_width * WATERMARK_WIDTH_FRACTION))
    image_path = WATERMARK_IMAGE or _find_default_watermark_image()
    if image_path and not os.path.isabs(image_path) and not os.path.exists(image_path):
        # Resolve relative WATERMARK_IMAGE paths against the project folder so
        # the .env entry works regardless of the worker's working directory.
        candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), image_path)
        if os.path.exists(candidate):
            image_path = candidate

    if not WATERMARK_TEXT and image_path:
        img = PILImage.open(image_path).convert("RGBA")
        scale = wm_width / max(img.width, 1)
        img = img.resize((wm_width, max(1, int(img.height * scale))), PILImage.LANCZOS)
    else:
        text = WATERMARK_TEXT or "OpenShorts"
        font = None
        for path in _WATERMARK_FONT_CANDIDATES:
            if os.path.exists(path):
                try:
                    font = ImageFont.truetype(path, 120)
                    break
                except Exception:
                    continue
        if font is None:
            font = ImageFont.load_default()
        probe = PILImage.new("RGBA", (4, 4))
        draw = ImageDraw.Draw(probe)
        bbox = draw.textbbox((0, 0), text, font=font)
        text_w = max(bbox[2] - bbox[0], 1)
        text_h = max(bbox[3] - bbox[1], 1)
        img = PILImage.new("RGBA", (text_w + 8, text_h + 8), (0, 0, 0, 0))
        ImageDraw.Draw(img).text((4 - bbox[0], 4 - bbox[1]), text, font=font, fill=(255, 255, 255, 255))
        scale = wm_width / img.width
        img = img.resize((wm_width, max(1, int(img.height * scale))), PILImage.LANCZOS)

    # Bake the global opacity into the alpha channel so every consumer
    # (frame blender, FFmpeg overlay) renders it equally subtle.
    r, g, b, a = img.split()
    a = a.point(lambda v: int(v * WATERMARK_OPACITY))
    img.putalpha(a)
    return img


def _build_watermark_blender(output_width, output_height):
    """Precompute the centered watermark blend for the OpenCV frame loop.
    Returns (premultiplied_bgr, inverse_alpha, x, y, w, h) or None."""
    if not WATERMARK_ENABLED:
        return None
    try:
        rgba = _render_watermark_rgba(output_width)
    except Exception as e:
        print(f"⚠️ Watermark disabled (render failed): {e}")
        return None
    arr = np.array(rgba, dtype=np.float32)
    h, w = arr.shape[:2]
    x = (output_width - w) // 2
    y = (output_height - h) // 2
    if x < 0 or y < 0 or h < 1 or w < 1:
        return None
    alpha = arr[:, :, 3:4] / 255.0
    bgr = arr[:, :, [2, 1, 0]]
    # Contiguous 3-channel float32 planes let OpenCV blend in one pass; the
    # arithmetic is the same float32 math as roi * (1 - alpha) + premul.
    premul = np.ascontiguousarray(bgr * alpha, dtype=np.float32)
    inv_alpha = np.ascontiguousarray(np.repeat(1.0 - alpha, 3, axis=2), dtype=np.float32)
    return (premul, inv_alpha, x, y, w, h)


def _apply_watermark(frame, blender):
    premul, inv_alpha, x, y, w, h = blender
    roi = frame[y:y + h, x:x + w]
    blended = cv2.add(cv2.multiply(roi, inv_alpha, dtype=cv2.CV_32F), premul)
    frame[y:y + h, x:x + w] = blended.astype(np.uint8)
    return frame


def analyze_scenes_strategy(video_path, scenes, layout_style="smart"):
    """
    Analyzes each scene to pick a layout: TRACK (zoom on one person),
    SPLIT (two people stacked) or GENERAL (blurred wide shot).
    Returns one evidence-backed SceneLayoutDecision per source shot.
    """
    if layout_style == "wide":
        return [
            SceneLayoutDecision("GENERAL", None, 1.0, "wide layout requested")
            for _ in scenes
        ]

    cap = cv2.VideoCapture(video_path)
    decisions = []

    if not cap.isOpened():
        return []

    frame_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0) or 1920
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0) or 30.0

    # Duration-aware coverage: short shots still get five observations;
    # long shots get up to 24 instead of being judged from five snapshots.
    plan = [sample_scene_frames(start.get_frames(), end.get_frames(), fps) for start, end in scenes]
    # Same indices as before, read in ONE forward pass over the clip.
    frames = frame_sampler.read_at(
        cap, [index for indices in plan for index in indices], max_forward=REFRAME_SAMPLE_MAX_FORWARD,
    )
    try:
        for frames_to_check in tqdm(plan, desc="   Analyzing Scenes"):
            face_samples = []
            person_samples = []
            for _index in frames_to_check:
                frame = next(frames, None)
                if frame is None:
                    continue

                # Full resolution on purpose: layout evidence stays exact.
                candidates = detect_face_candidates(frame)
                face_samples.append([c['box'] for c in candidates])
                if layout_style != "zoom":
                    person_samples.append(detect_person_boxes(frame))

            decision = decide_scene_layout_detailed(
                face_samples, frame_width, layout_style=layout_style,
                person_samples=person_samples,
            )
            decisions.append(decision)
    finally:
        cap.release()
    return decisions

def detect_scenes(video_path):
    scene_manager = SceneManager()
    scene_manager.add_detector(ContentDetector())
    if open_video is not None:
        video = open_video(video_path)
        scene_manager.detect_scenes(video=video)
        scene_list = scene_manager.get_scene_list()
        fps = video.frame_rate
    else:
        video_manager = VideoManager([video_path])
        video_manager.set_downscale_factor()
        video_manager.start()
        scene_manager.detect_scenes(frame_source=video_manager)
        scene_list = scene_manager.get_scene_list()
        fps = video_manager.get_framerate()
        video_manager.release()
    return scene_list, fps

def get_video_resolution(video_path):
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise IOError(f"Could not open video file {video_path}")
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap.release()
    return width, height


def sanitize_filename(filename):
    """Remove invalid characters from filename."""
    # '#' breaks clip URLs: the browser parses it as a fragment, so files
    # named after hashtag-titles could never be requested by the frontend.
    filename = re.sub(r'[<>:"/\\|?*#]', '', filename)
    filename = filename.replace(' ', '_')
    return filename[:100]


def _make_ytdlp_progress_hooks():
    """Create per-download yt-dlp hooks with isolated throttling state."""
    progress_state = {"last_emit": 0.0, "last_bucket": -1, "downloaded_by_file": {}}

    def download_progress_hook(data):
        if data.get("status") != "downloading":
            return
        total_bytes = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        downloaded = data.get("downloaded_bytes") or 0
        track = "audio" if (data.get("info_dict") or {}).get("vcodec") == "none" else "video"
        if not total_bytes:
            # Unknown total size: a percentage is impossible, but received
            # bytes are real work. Without marking them the download
            # operation's freeze deadline would kill a healthy long download
            # after BLOCKING_OPERATION_STALL_SECONDS even though data flows.
            # bestvideo+bestaudio arrives as separate files whose byte
            # counters restart at zero, so movement is tracked per file — a
            # shared counter would read the second stream as "no new bytes"
            # until it outgrew the first one. The dict stays tiny: one entry
            # per downloaded file of this job.
            file_key = data.get("filename") or data.get("tmpfilename") or ""
            seen_bytes = progress_state["downloaded_by_file"]
            if downloaded > seen_bytes.get(file_key, 0):
                seen_bytes[file_key] = downloaded
                JOB_REPORTER.heartbeat(
                    f"Downloading {track}... {downloaded / 1_000_000:.1f} MB "
                    "(total size unknown)",
                    counts_as_work=True,
                    category="download",
                )
            else:
                JOB_REPORTER.heartbeat(message=f"Downloading {track}...", category="download")
            return
        percent = max(0.0, min(100.0, (downloaded / total_bytes) * 100.0))
        now = time.time()
        bucket = int(percent // 5)
        if now - progress_state["last_emit"] < 1.0 and bucket == progress_state["last_bucket"]:
            return
        progress_state["last_emit"] = now
        progress_state["last_bucket"] = bucket
        yt_dlp_eta = data.get("eta")
        phase_eta = None
        if yt_dlp_eta is not None:
            phase_eta = float(yt_dlp_eta) + _estimated_merge_seconds(JOB_REPORTER.video_duration)
        JOB_REPORTER.progress(
            percent * 0.98,
            message=f"Downloading {track}... {percent:.1f}%",
            important=bucket % 2 == 0,
            eta_seconds=phase_eta,
            eta_is_estimated=phase_eta is not None,
            category="download",
        )

    def download_postprocessor_hook(data):
        # yt-dlp muxes the separate video/audio streams with FFmpeg after the
        # download. This operation has its own ETA and freeze deadline because
        # yt-dlp does not publish byte progress while FFmpegMerger is running.
        name = data.get("postprocessor") or "post-processing"
        status = data.get("status")
        if status == "started":
            label = "Merging video and audio..." if "Merger" in name else f"Post-processing ({name})..."
            expected_seconds = _estimated_merge_seconds(JOB_REPORTER.video_duration)
            timeout_seconds = max(
                MERGE_MIN_STALL_SECONDS,
                int(math.ceil(expected_seconds * MERGE_STALL_MULTIPLIER)),
            )
            JOB_REPORTER.begin_operation(
                f"yt-dlp:{name}",
                timeout_seconds=timeout_seconds,
                expected_seconds=expected_seconds,
                message=label,
                category="download",
            )
            # 100% means the entire download phase is done. Keep one final
            # percent for muxing and publish its own non-zero ETA.
            JOB_REPORTER.progress(
                99.0,
                message=label,
                important=True,
                phase_eta_seconds=int(round(expected_seconds)),
                eta_is_estimated=True,
                category="download",
            )
        elif status == "finished":
            JOB_REPORTER.finish_operation(
                message=f"Post-processing ({name}) finished.",
                category="download",
            )
        else:
            JOB_REPORTER.heartbeat(f"Post-processing ({name}): {status}", category="download")

    return download_progress_hook, download_postprocessor_hook


_YOUTUBE_REFUSAL_PATTERNS = (
    re.compile(r"\bhttp(?:\s+error)?\s*(?:403|429)\b", re.IGNORECASE),
    re.compile(r"\bstatus(?:\s+code)?\s*[:=]?\s*(?:403|429)\b", re.IGNORECASE),
    re.compile(r"\bfragment(?:\s+\d+)?\s+not\s+found\b", re.IGNORECASE),
    re.compile(
        r"\bunable to download video data\b.*\b(?:connection reset(?: by peer)?|"
        r"remote end closed connection|connection aborted|timed? out)\b",
        re.IGNORECASE,
    ),
)
_YOUTUBE_REFUSAL_MARKERS = (
    "sign in to confirm you're not a bot",
    "sign in to confirm you’re not a bot",
)


def _is_youtube_refusal(error):
    """True when YouTube blocked the transfer itself, rather than something on
    our side failing. Only these are worth retrying with a different format or
    session — a full disk or a dead URL would fail the same way every time."""
    text = str(error)
    lowered = text.lower()
    return (
        any(pattern.search(text) for pattern in _YOUTUBE_REFUSAL_PATTERNS)
        or any(marker in lowered for marker in _YOUTUBE_REFUSAL_MARKERS)
    )


_DOWNLOADED_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".mov", ".m4v")


def _find_downloaded_video(output_dir, sanitized_title):
    """Return the merged or single-file download result, or None.

    Per-format files (Title.f137.mp4, Title.f140.m4a) and fragments do not
    count: yt-dlp leaves them behind when it skips one format of a pair.
    """
    expected = os.path.join(output_dir, f"{sanitized_title}.mp4")
    if os.path.exists(expected):
        return expected
    for name in sorted(os.listdir(output_dir)):
        if name.startswith(sanitized_title) and name[len(sanitized_title):].lower() in _DOWNLOADED_VIDEO_SUFFIXES:
            return os.path.join(output_dir, name)
    return None


def download_youtube_video(url, output_dir=".", resume=False):
    """
    Downloads a YouTube video using yt-dlp.
    Returns the path to the downloaded video and the video title.

    With resume=True already finished format files and .part fragments are kept
    so a re-download after an interrupted job continues instead of starting over.
    """
    from security import validate_youtube_url
    validate_youtube_url(url)
    print(f"🔍 Debug: yt-dlp version: {yt_dlp.version.__version__}")
    print("📥 Downloading video from YouTube...")
    step_start_time = time.time()
    base_options = youtube_base_options()
    max_bytes = base_options['max_filesize']
    limit_gb = max_bytes / 1024 ** 3
    download_progress_hook, download_postprocessor_hook = _make_ytdlp_progress_hooks()

    # The pre-flight quality probe uses the same sessions and JS runtime.
    auth_attempts = youtube_auth_attempts()
    _COMMON_YDL_OPTS = {
        'quiet': False,
        'verbose': True,
        'no_warnings': False,
        'socket_timeout': 30,
        'retries': 10,
        'fragment_retries': 10,
        **base_options,
        'postprocessor_hooks': [download_postprocessor_hook],
    }

    # --- Smart retry: probe both configs and keep the one offering the best
    # --- quality. YouTube silently limits some clients/cookie states to the
    # --- muxed 360p format; without this check we'd process mush without warning.
    probe_results = []
    errors = []
    for attempt_name, auth_options in auth_attempts:
        attempt_opts = {**_COMMON_YDL_OPTS, **auth_options}
        try:
            print(f"🔄 Trying download mode: {attempt_name}...")
            with JOB_REPORTER.operation(
                f"yt-dlp metadata probe ({attempt_name})",
                timeout_seconds=YTDLP_PROBE_STALL_SECONDS,
                message=f"Reading YouTube metadata ({attempt_name}).",
                category="download",
            ):
                with open_youtube_dl(attempt_opts, yt_dlp.YoutubeDL) as ydl:
                    probe = ydl.extract_info(url, download=False)
            video_formats, eligible = youtube_video_formats(probe.get('formats') or [], max_bytes)
            if not video_formats:
                print(f"⚠️ {attempt_name}: No video formats found, trying next mode...")
                continue
            offered_height = max(f.get('height') or 0 for f in video_formats)
            heights = {f.get('height') or 0 for f in eligible}
            max_height = max(heights, default=0)
            print(f"✅ {attempt_name}: {len(eligible)} of {len(video_formats)} video formats within the size limit.")
            probe_results.append((attempt_name, attempt_opts, probe, heights, offered_height))
            if max_height >= 1080:
                break
        except Exception as e:
            errors.append(e)
            print(f"⚠️ {attempt_name} failed: {youtube_failure_message([e])}")

    if not probe_results:
        raise YouTubeDownloadError(youtube_failure_message(errors)) from None

    attempt_name, attempt_opts, info, heights, offered_height = max(
        probe_results, key=lambda item: max(item[3], default=-1),
    )

    # Publish the duration from the probe: every ETA below the download scales
    # with it, and waiting for the post-download probe would leave the whole
    # download phase without a total estimate.
    probed_duration = info.get('duration')
    if probed_duration:
        JOB_REPORTER.heartbeat(
            "Video metadata loaded.",
            force=True,
            video_duration_seconds=round(float(probed_duration), 3),
            category="download",
        )

    video_title = info.get('title', 'youtube_video')
    sanitized_title = sanitize_filename(video_title)
    
    output_template = os.path.join(".", f'{sanitized_title}.%(ext)s')
    expected_file = os.path.join(output_dir, f'{sanitized_title}.mp4')
    if resume and os.path.exists(expected_file) and _reusable_merged_download(expected_file):
        print("✅ Reusing the already complete merged source video.")
        JOB_REPORTER.progress(100.0, message="Download already complete.", important=True, category="download")
        return expected_file, sanitized_title
    if not heights:
        raise YouTubeDownloadError(
            f"No complete YouTube format fits the {limit_gb:g} GB download limit per file. "
            "Use a shorter video or raise OPENSHORTS_MAX_DOWNLOAD_GB."
        )
    if os.path.exists(expected_file):
        os.remove(expected_file)
        print("🗑️  Removed existing file before downloading video")

    best_height = max(heights)
    print(f"🎯 Downloading via {attempt_name} (best available: {best_height}p)")
    if best_height < offered_height:
        JOB_REPORTER.warning(
            f"The {limit_gb:g} GB limit per file rules out {offered_height}p. "
            f"Trying up to {best_height}p instead.",
            category="download",
        )
    elif 0 < best_height < 720:
        JOB_REPORTER.warning(
            f"YouTube only offered {best_height}p for this video — clips will look soft. "
            "Fix: re-export cookies from a FRESH incognito session (log in, open "
            "youtube.com/robots.txt, export, close the window and never reuse it) "
            "and update yt-dlp (pip install -U yt-dlp), then re-process.",
            category="download",
        )

    height = best_height
    excluded = set()
    refresh_formats = False

    def public_formats(options):
        with JOB_REPORTER.operation("YouTube public format check",
                                    timeout_seconds=YTDLP_PROBE_STALL_SECONDS,
                                    message="Checking smaller public formats.", category="download"):
            with open_youtube_dl(options, yt_dlp.YoutubeDL) as ydl:
                public = ydl.extract_info(url, download=False)
        _, eligible = youtube_video_formats(public.get("formats") or [], max_bytes, excluded)
        return public, {f.get("height") or 0 for f in eligible}

    attempt_label = f"best available ({best_height}p)"
    while True:
        transfer = YouTubeTransfer(output_dir, max_bytes)
        ydl_opts = {
            **attempt_opts,
            'format': youtube_format_spec(max_bytes, height, excluded),
            'outtmpl': output_template,
            'paths': transfer.paths,
            'match_filter': transfer.track_selection,
            'progress_hooks': [transfer.check_progress, download_progress_hook],
            'merge_output_format': 'mp4',
            # A resume must reuse the format files a killed run already finished.
            # Overwriting them would re-download gigabytes just to redo the merge.
            'overwrites': not resume,
            'continuedl': True,
        }

        try:
            with JOB_REPORTER.operation(
                "yt-dlp download",
                timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
                message=f"YouTube download worker started ({attempt_label}).",
                category="download",
            ):
                with open_youtube_dl(ydl_opts, yt_dlp.YoutubeDL) as ydl:
                    ydl.download([url])
        except DownloadSizeExceeded as e:
            reason = str(e)
        except Exception as e:
            # Transfer refusals can depend on the session. A size failure
            # instead needs a smaller format, even on an anonymous resume.
            authenticated = attempt_opts.get('cookiefile') is not None or attempt_opts.get('cookiesfrombrowser')
            if not _is_youtube_refusal(e) or (height <= 1080 and not authenticated):
                message = youtube_failure_message([e])
                if message != str(e):
                    raise YouTubeDownloadError(message) from None
                raise
            if height > 1080:
                height = 1080
                next_label = "1080p"
            else:
                attempt_opts = {**attempt_opts, 'cookiefile': None, 'cookiesfrombrowser': None}
                refresh_formats = True
                next_label = f"{height}p without cookies"
            JOB_REPORTER.warning(
                f"YouTube refused the download ({attempt_label}): {e}. "
                f"Retrying with {next_label} in {YTDLP_REFUSAL_BACKOFF_SECONDS}s.",
                category="download",
            )
            print(f"⚠️ YouTube refused the {attempt_label} download — falling back to {next_label}.")
            attempt_label = next_label
            time.sleep(YTDLP_REFUSAL_BACKOFF_SECONDS)
            continue
        else:
            downloaded_file = _find_downloaded_video(output_dir, sanitized_title)
            if downloaded_file:
                break
            # yt-dlp can silently skip a stream before the first progress
            # hook, especially on resume. Audio and .part files never count.
            reason = f"No complete video file was produced (per-file download limit: {limit_gb:g} GB)."

        # A successful public transfer needs no extra probe. On a size
        # failure its track IDs and heights may differ from the first probe.
        if refresh_formats:
            info, heights = public_formats(attempt_opts)
            refresh_formats = False
        # A failed audio track needs a different audio format, not a smaller
        # picture. Exclude the missing track and keep the best remaining height.
        # Without a unique failed track, strictly lower the resolution instead.
        failed = next(iter(transfer.pending)) if len(transfer.pending) == 1 else None
        if (failed and failed not in excluded and re.fullmatch(r'[\w.-]+', failed)
                and any(f.get('format_id') == failed for f in info.get('formats') or [])):
            excluded.add(failed)
            _, eligible = youtube_video_formats(info['formats'], max_bytes, excluded)
            heights = {f.get('height') or 0 for f in eligible}
            next_height = max((h for h in heights if h <= height), default=None)
        else:
            next_height = max((h for h in heights if 0 < h < height), default=None)
        if next_height is None and (attempt_opts.get("cookiefile") is not None
                                    or attempt_opts.get("cookiesfrombrowser")):
            # The first >=1080p probe stops early. A size skip can still
            # leave lower-resolution public formats that were never probed.
            attempt_opts = dict(_COMMON_YDL_OPTS, cookiefile=None, cookiesfrombrowser=None)
            info, heights = public_formats(attempt_opts)
            next_height = max((h for h in heights if h <= height), default=None)
        if next_height is None:
            raise YouTubeDownloadError(
                f"{reason} No other complete format is available. "
                "Check the download log or raise OPENSHORTS_MAX_DOWNLOAD_GB if the file is too large."
            )
        JOB_REPORTER.warning(
            f"{attempt_label}: {reason} Trying another format up to {next_height}p with the {limit_gb:g} GB limit.",
            category="download",
        )
        height = next_height
        attempt_label = f"up to {height}p"

    step_end_time = time.time()
    JOB_REPORTER.progress(100.0, message="Download complete.", important=True, category="download")
    print(f"✅ Video downloaded in {step_end_time - step_start_time:.2f}s: {downloaded_file}")
    
    return downloaded_file, sanitized_title

def _finalize_clip_passthrough(input_video, final_output_video, progress_callback=None,
                               target_size=None):
    """Finish a clip without reframing (original output, or source already in
    the target aspect). Applies the watermark via FFmpeg overlay if enabled;
    otherwise remuxes with faststart only.

    target_size=(w, h) scales an on-aspect vertical/square source to the
    delivery size (cover scale + centre crop). None keeps the source size:
    the original format and the long video never pass it."""
    if os.path.exists(final_output_video):
        os.remove(final_output_video)
    if progress_callback:
        progress_callback(5.0, "Finalizing clip without reframing...")

    width = height = None
    if target_size or WATERMARK_ENABLED:
        try:
            width, height = get_video_resolution(input_video)
        except Exception as e:
            print(f"⚠️ Could not read the clip size: {e}")
    scale_filter = None
    if target_size:
        scale_filter = delivery_scale_filter(width, height, *target_size, upscale=SHORTS_UPSCALE_INTERPOLATION)
        if not scale_filter and video_encoding.source_rotation(input_video):
            # A rotated phone clip is already the right size on screen, but a
            # stream copy keeps it coded 1920x1080 plus a rotation tag, and
            # the hook layer sizes itself from the coded size. FFmpeg rotates
            # the frames upright on any re-encode.
            scale_filter = "setsar=1"
        if scale_filter:
            width, height = target_size

    wm_png = None
    if WATERMARK_ENABLED:
        try:
            wm_png = f"{os.path.splitext(final_output_video)[0]}_wm.png"
            _render_watermark_rgba(width).save(wm_png)
        except Exception as e:
            print(f"⚠️ Watermark skipped (render failed): {e}")
            wm_png = None

    def _build_watermarked(attempt):
        base = f'[0:v]{scale_filter}[base];[base]' if scale_filter else '[0:v]'
        return [
            'ffmpeg', '-y', *attempt.input_args, '-i', input_video, '-i', wm_png,
            '-filter_complex',
            f'{base}[1:v]overlay=(W-w)/2:(H-h)/2:format=auto,{EVEN_PAD_FILTER}',
            *attempt.video_args, '-pix_fmt', 'yuv420p',
            '-c:a', 'copy', '-movflags', '+faststart', final_output_video,
        ]

    def _build_scaled(attempt):
        return [
            'ffmpeg', '-y', *attempt.input_args, '-i', input_video,
            '-vf', f'{scale_filter},{EVEN_PAD_FILTER}',
            *attempt.video_args, '-pix_fmt', 'yuv420p',
            '-c:a', 'copy', '-movflags', '+faststart', final_output_video,
        ]

    try:
        if wm_png or scale_filter:
            video_encoding.run_encode(
                _build_watermarked if wm_png else _build_scaled,
                tier=video_encoding.FINAL,
                label="Watermark finalize" if wm_png else "Delivery scale",
                output_path=final_output_video,
                source=input_video,
                width=width,
                height=height,
                warn=JOB_REPORTER.warning,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=1800,
            )
        else:
            subprocess.run(
                ['ffmpeg', '-y', '-i', input_video, '-c', 'copy', '-movflags', '+faststart', final_output_video],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=1800,
            )
    except subprocess.TimeoutExpired:
        print("\n   ❌ Passthrough finalize timed out after 1800s.")
        return False
    except subprocess.CalledProcessError as e:
        print("\n   ❌ Passthrough finalize failed.")
        print("   Stderr:", (e.stderr or b"").decode(errors="replace"))
        return False
    finally:
        if wm_png and os.path.exists(wm_png):
            os.remove(wm_png)

    print(f"   ✅ Clip saved to {final_output_video}")
    if progress_callback:
        progress_callback(100.0, f"Saved {os.path.basename(final_output_video)}")
    return True


def _render_clip(input_video, final_output_video, output_format="vertical", layout_style="smart", progress_callback=None):
    """Route a cut clip through the right renderer for the chosen output format.
    Legacy ``auto``/``horizontal`` values are accepted for saved jobs and map
    to the explicit ``vertical``/``original`` choices."""
    output_format = normalize_output_format(output_format)
    # Render into a sibling file and move it into place only when complete.
    # The dashboard polls the job directory for finished clips while rendering
    # runs; a half-written MP4 under the final name shows up as a "ready" clip
    # that then fails to play until a manual reload.
    partial_output = _partial_render_path(final_output_video)
    _remove_quietly(partial_output)
    layout_record = {}
    if output_format == "original":
        success = _finalize_clip_passthrough(input_video, partial_output, progress_callback)
    else:
        aspect = output_aspect_ratio(output_format)
        success = process_video_to_vertical(input_video, partial_output, progress_callback,
                                            aspect_ratio=aspect, layout_style=layout_style,
                                            layout_record=layout_record)
    if not success:
        _remove_quietly(partial_output)
        return False
    os.replace(partial_output, final_output_video)
    # Named after the final file, not the partial one, because that is the
    # name the clip metadata keeps.
    _record_layout_timeline(final_output_video, layout_record)
    return True


def _record_layout_timeline(final_output_video, layout_record):
    """Write which layout each scene of the clip got, next to the clip.

    Best effort: the clip is already in place, and a missing timeline only
    means ``auto`` captions stay at the bottom. A render without a timeline
    (passthrough, original format) removes a stale one from an earlier render
    under the same name.
    """
    sidecar = caption_placement.layout_sidecar_path(final_output_video)
    segments = (layout_record or {}).get("segments")
    try:
        if segments:
            _save_json_file(sidecar, caption_placement.layout_timeline_payload(
                segments, layout_record.get("fps") or 0,
            ))
            return
    except Exception as exc:
        print(f"⚠️ Could not record the layout timeline of {final_output_video}: {exc}")
    _remove_quietly(sidecar)


def _record_face_sample(face_samples, scene_index, face_box, crop_box):
    """Remember where a detected face lands in the drawn frame (the crop is
    scaled to the full output). Never lets a bad value stop the render."""
    try:
        band = caption_placement.face_band_in_crop(face_box, crop_box)
        if band is not None:
            face_samples.setdefault(scene_index, []).append(band)
    except Exception:
        pass


def _partial_render_path(final_output_video):
    directory, filename = os.path.split(final_output_video)
    return os.path.join(directory, f"temp_partial_{filename}")


def _remove_quietly(path):
    """A stale scratch file that cannot be removed (Windows lock, permissions)
    must not turn into a crash of the whole render."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        print(f"⚠️ Could not remove scratch file {path}: {exc}")


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _full_render_filename(output_dir, video_title, output_format):
    suffix = normalize_output_format(output_format)
    return os.path.join(output_dir, f"{video_title}_{suffix}.mp4")


def process_video_to_vertical(input_video, final_output_video, progress_callback=None, aspect_ratio=ASPECT_RATIO,
                              layout_style="smart", video_encoder=None, _reuse_analysis=None,
                              layout_record=None):
    """
    Core logic to convert horizontal video to vertical using scene detection and Active Speaker Tracking (MediaPipe).

    video_encoder="x264" forces the CPU encoder; it is used to redo a clip
    whose GPU encoder died mid-stream. _reuse_analysis (scenes, fps and
    scene decisions of that first run) skips detection and analysis then.
    layout_record: a dict that receives the rendered layout per scene
    ("segments", "fps") once the clip is complete. A passthrough leaves it
    empty.
    """
    script_start_time = time.time()

    # Define temporary file paths based on the output name
    base_name = os.path.splitext(final_output_video)[0]
    temp_video_output = f"{base_name}_temp_video.mp4"
    temp_audio_output = f"{base_name}_temp_audio.aac"

    # Clean up previous temp files if they exist
    if os.path.exists(temp_video_output): os.remove(temp_video_output)
    if os.path.exists(temp_audio_output): os.remove(temp_audio_output)
    if os.path.exists(final_output_video): os.remove(final_output_video)

    # Smart source detection: if the source is already in the target aspect
    # (e.g. phone footage for 9:16), reframing would only crop it — pass it
    # through untouched instead.
    src_width, src_height = get_video_resolution(input_video)
    if src_width and src_height and abs((src_width / src_height) - aspect_ratio) < 0.02:
        target_size = (
            delivery_dimensions(src_width, src_height, aspect_ratio, SHORTS_DELIVERY_WIDTH)
            if SHORTS_DELIVERY_WIDTH else None
        )
        delivery_note = f", delivering {target_size[0]}x{target_size[1]}" if target_size else ""
        print(f"🎬 Source already matches target aspect ({src_width}x{src_height}) — "
              f"skipping reframing{delivery_note}.")
        return _finalize_clip_passthrough(
            input_video, final_output_video, progress_callback, target_size=target_size,
        )

    print(f"🎬 Processing clip: {input_video}")
    if _reuse_analysis:
        print("   Step 1: Reusing the scenes of the first render...")
        scenes, fps = _reuse_analysis["scenes"], _reuse_analysis["fps"]
        scenes_seconds = 0.0
    else:
        print("   Step 1: Detecting scenes...")
        if progress_callback:
            progress_callback(2.0, "Detecting scenes...")
        stage_started = time.perf_counter()
        scenes, fps = detect_scenes(input_video)
        scenes_seconds = time.perf_counter() - stage_started

    if not scenes:
        print("   ℹ️ No cuts detected. Analyzing the full clip as one scene.")
        # A continuous shot is valid input: treat the whole clip as one scene.
        cap = cv2.VideoCapture(input_video)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()
        from scenedetect import FrameTimecode
        scenes = [(FrameTimecode(0, fps), FrameTimecode(total_frames, fps))]

    print(f"   ✅ Found {len(scenes)} scenes.")

    print("\n   🧠 Step 2: Preparing Active Tracking...")
    if progress_callback and not _reuse_analysis:
        progress_callback(8.0, "Preparing active tracking...")
    original_width, original_height = src_width, src_height

    OUTPUT_WIDTH, OUTPUT_HEIGHT = delivery_dimensions(
        original_width, original_height, aspect_ratio, SHORTS_DELIVERY_WIDTH,
    )

    # The crop window comes from the SOURCE size only (SmoothedCameraman
    # derives crop_width/height from it); the output pair is just the size
    # every composed frame is resampled to.
    cameraman = SmoothedCameraman(OUTPUT_WIDTH, OUTPUT_HEIGHT, original_width, original_height, aspect_ratio=aspect_ratio)
    print(f"   📐 Delivery {OUTPUT_WIDTH}x{OUTPUT_HEIGHT} from {original_width}x{original_height} "
          f"(crop {cameraman.crop_width}x{cameraman.crop_height}, upscale {SHORTS_UPSCALE_INTERPOLATION})")
    watermark = _build_watermark_blender(OUTPUT_WIDTH, OUTPUT_HEIGHT)
    
    # --- New Strategy: Per-Scene Analysis ---
    print("\n   🤖 Step 3: Analyzing Scenes for Strategy (Single vs Group)...")
    if _reuse_analysis:
        scene_decisions = list(_reuse_analysis["scene_decisions"])
        analysis_seconds = 0.0
    else:
        if progress_callback:
            progress_callback(14.0, "Analyzing scene strategy...")
        stage_started = time.perf_counter()
        scene_decisions = analyze_scenes_strategy(input_video, scenes, layout_style=layout_style)
        analysis_seconds = time.perf_counter() - stage_started
    if len(scene_decisions) != len(scenes):
        # A failed analysis must not guess a tight crop.  GENERAL preserves
        # everyone until a future run can collect valid evidence.
        scene_decisions = [
            SceneLayoutDecision("GENERAL", None, 0.0, "scene analysis unavailable")
            for _ in scenes
        ]
    scene_strategies = [decision.strategy for decision in scene_decisions]
    scene_split_centers = [decision.split_centers for decision in scene_decisions]
    scene_confidences = [decision.confidence for decision in scene_decisions]

    # Only low-confidence, short GENERAL islands may be widened.  Confident
    # close-ups and long SPLIT shots are source edits and must survive.
    scene_seconds = [
        max(0.0, (s_end.get_frames() - s_start.get_frames()) / max(float(fps or 0), 1.0))
        for s_start, s_end in scenes
    ]
    smoothed = smooth_scene_strategies(
        scene_strategies,
        scene_seconds,
        scene_confidences=scene_confidences,
    )
    if smoothed != scene_strategies:
        flips = sum(1 for a, b in zip(smoothed, scene_strategies) if a != b)
        print(f"   🧘 Stabilized layout plan: {flips} scene(s) smoothed to avoid layout flicker.")
    scene_strategies, scene_split_centers = inherit_split_centers(smoothed, scene_split_centers)

    layout_seconds = {}
    for strategy, duration in zip(scene_strategies, scene_seconds):
        layout_seconds[strategy] = layout_seconds.get(strategy, 0.0) + duration
    total_planned_seconds = max(sum(scene_seconds), 0.001)
    layout_summary = ", ".join(
        f"{seconds:.1f}s {name} ({seconds / total_planned_seconds:.0%})"
        for name, seconds in sorted(layout_seconds.items())
    )
    print(f"   🎛️ Layout plan ({layout_style}): {layout_summary}")
    for index, ((scene_start, scene_end), strategy, confidence, decision) in enumerate(zip(
        scenes,
        scene_strategies,
        scene_confidences,
        scene_decisions,
    )):
        start_seconds = scene_start.get_frames() / max(float(fps or 0), 1.0)
        end_seconds = scene_end.get_frames() / max(float(fps or 0), 1.0)
        reason = decision.reason if strategy == decision.strategy else f"safe smoothing from {decision.strategy}"
        observed_counts = decision.person_counts or decision.face_counts
        observed_people = (
            sorted(observed_counts)[len(observed_counts) // 2]
            if observed_counts else 0
        )
        print(
            f"      {index + 1:02d} {start_seconds:06.2f}-{end_seconds:06.2f}s "
            f"{strategy:<7} people={observed_people} confidence={confidence:.2f} | {reason}"
        )
    
    print("\n   ✂️ Step 4: Processing video frames...")
    if progress_callback:
        progress_callback(20.0, "Processing video frames...")
    
    # The size check and the cached NVENC probe run before any frame is made.
    encode_attempt = video_encoding.encode_attempts(
        video_encoding.REFRAME, width=OUTPUT_WIDTH, height=OUTPUT_HEIGHT, encoder=video_encoder,
    )[0]
    command = video_encoding.reframe_pipe_command(
        OUTPUT_WIDTH, OUTPUT_HEIGHT, fps, temp_video_output, video_args=encode_attempt.video_args,
    )
    encoder_died = False
    encode_started = time.monotonic()

    ffmpeg_process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    # Drain stderr while frames are being written. Reading it only after the
    # frame loop lets the pipe fill up on long clips: ffmpeg then blocks on
    # its write, we block on stdin.write, and the job hangs until the watchdog
    # kills it.
    stderr_chunks = []

    def _drain_stderr():
        try:
            stderr_chunks.append(ffmpeg_process.stderr.read())
        except Exception:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True, name="ffmpeg-stderr")
    stderr_thread.start()

    cap = cv2.VideoCapture(input_video)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    
    frame_number = 0
    current_scene_index = 0
    
    # Pre-calculate scene boundaries
    scene_boundaries = []
    for s_start, s_end in scenes:
        scene_boundaries.append((s_start.get_frames(), s_end.get_frames()))

    # Seconds, not frame counts: the source may be 24, 30, 50 or 60 fps.
    # HOLD is a first-class state and therefore never invokes YOLO fallback.
    speaker_tracker = SpeakerTracker(
        stabilization_seconds=2.0,
        cooldown_seconds=3.0,
        lost_timeout_seconds=2.0,
        fallback_stabilization_seconds=1.0,
    )
    previous_scene_index = None
    fps_value = max(float(fps or 0), 1.0)
    artificial_switches = 0
    scene_had_target = False
    # Evidence cadence only: the tracker's thresholds stay in seconds.
    detect_stride = effective_detect_stride(fps_value, REFRAME_DETECT_STRIDE)
    yolo_throttle = FallbackThrottle(REFRAME_YOLO_INTERVAL_SECONDS)
    face_calls = yolo_calls = 0
    detect_seconds = 0.0
    # Where the tracked face lands in each TRACK scene, for caption placement.
    face_samples = {}
    reader = (
        frame_sampler.FramePrefetcher(cap, REFRAME_DECODE_PREFETCH)
        if REFRAME_DECODE_PREFETCH > 0 and cap.isOpened() else None
    )
    loop_started = time.perf_counter()

    last_progress_emit = time.time()
    try:
        while True:
            if reader is not None:
                ret, frame = reader.read()
            elif cap.isOpened():
                ret, frame = cap.read()
            else:
                break
            if not ret:
                break

            # Update Scene Index
            while current_scene_index < len(scene_boundaries) - 1:
                _, end_f = scene_boundaries[current_scene_index]
                if frame_number < end_f:
                    break
                current_scene_index += 1

            # Determine Strategy for current frame based on scene
            current_strategy = scene_strategies[current_scene_index] if current_scene_index < len(scene_strategies) else 'TRACK'
            is_scene_start = current_scene_index != previous_scene_index
            if is_scene_start:
                # A source cut is a legitimate new composition.  Stale face
                # IDs, fallback candidates and camera centers must not cross it.
                speaker_tracker.reset()
                cameraman.reset()
                yolo_throttle.reset()
                scene_had_target = False
                previous_scene_index = current_scene_index

            # Apply Strategy
            split_centers = (
                scene_split_centers[current_scene_index]
                if current_strategy == 'SPLIT' and current_scene_index < len(scene_split_centers)
                else None
            )
            if current_strategy == 'SPLIT' and split_centers:
                # Two-person shot -> both people large, stacked (9:16) or
                # side by side (1:1). Fixed per scene = calm framing.
                output_frame = create_split_frame(
                    frame, OUTPUT_WIDTH, OUTPUT_HEIGHT, split_centers,
                    stacked=(OUTPUT_HEIGHT > OUTPUT_WIDTH),
                )

            elif current_strategy == 'GENERAL' or current_strategy == 'SPLIT':
                # "Plano General" -> Blur Background + Fit Width
                # (also the fallback for SPLIT scenes without face centers)
                output_frame = create_general_frame(frame, OUTPUT_WIDTH, OUTPUT_HEIGHT)

            else:
                # "Single Speaker" -> Track & Crop
                face_box = None
                if is_scene_start or frame_number % detect_stride == 0:
                    detect_started = time.perf_counter()
                    timestamp_seconds = frame_number / fps_value
                    candidates = detect_face_candidates(frame)
                    face_calls += 1
                    target_decision = speaker_tracker.get_target(
                        candidates,
                        timestamp_seconds,
                        original_width,
                    )
                    if target_decision.state == TargetState.TARGET:
                        if scene_had_target and target_decision.reason == "replacement face stayed stable":
                            artificial_switches += 1
                        cameraman.update_target(target_decision.box)
                        scene_had_target = True
                        # A face box; the YOLO person fallback below is not.
                        face_box = target_decision.box
                    elif (
                        target_decision.state == TargetState.LOST
                        and person_fallback_due(speaker_tracker, yolo_throttle, timestamp_seconds)
                    ):
                        # LOST means the previous subject is genuinely gone.
                        # HOLD intentionally does nothing and can never reach
                        # this fallback branch. A throttled tick gives the
                        # tracker no evidence at all.
                        person_box = detect_person_yolo(frame)
                        yolo_calls += 1
                        fallback_decision = speaker_tracker.consider_person_fallback(
                            person_box,
                            timestamp_seconds,
                            original_width,
                        )
                        if fallback_decision.state == TargetState.TARGET:
                            if scene_had_target and fallback_decision.reason == "stable YOLO fallback target":
                                artificial_switches += 1
                            cameraman.update_target(fallback_decision.box)
                            scene_had_target = True
                    detect_seconds += time.perf_counter() - detect_started

                x1, y1, x2, y2 = cameraman.get_crop_box(force_snap=is_scene_start)
                if y2 > y1 and x2 > x1:
                    output_frame = _resize_frame(frame[y1:y2, x1:x2], OUTPUT_WIDTH, OUTPUT_HEIGHT)
                    if face_box is not None:
                        _record_face_sample(face_samples, current_scene_index, face_box, (x1, y1, x2, y2))
                else:
                    output_frame = _resize_frame(frame, OUTPUT_WIDTH, OUTPUT_HEIGHT)

            if watermark is not None:
                output_frame = _apply_watermark(output_frame, watermark)

            try:
                # Hand the frame buffer to the pipe without a tobytes() copy.
                ffmpeg_process.stdin.write(memoryview(np.ascontiguousarray(output_frame)).cast("B"))
            except OSError:
                # POSIX raises BrokenPipeError, Windows EINVAL: the encoder exited.
                encoder_died = True
                break
            frame_number += 1
            if progress_callback and (time.time() - last_progress_emit >= 2.0 or frame_number == total_frames):
                frame_progress = 20.0 + (70.0 * (frame_number / max(total_frames, 1)))
                progress_callback(frame_progress, f"Processing video frames... {frame_number}/{total_frames}")
                last_progress_emit = time.time()

        try:
            ffmpeg_process.stdin.close()
        except OSError:
            encoder_died = True
        ffmpeg_process.wait()
    finally:
        released = reader.close() if reader is not None else True
        if released:
            cap.release()
        else:
            print("   ⚠️ Decode thread did not stop; leaving the capture open.")
        # If the frame loop aborted (exception/cancel), don't leak the encoder subprocess.
        if ffmpeg_process.poll() is None:
            ffmpeg_process.terminate()
            try:
                ffmpeg_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                ffmpeg_process.kill()
        stderr_thread.join(timeout=5)
        stderr_output = b"".join(stderr_chunks).decode(errors="replace")

    print(f"   🎥 Artificial camera switches: {artificial_switches}")
    print(
        f"   ⏱️ Reframe: scenes {scenes_seconds:.1f}s, strategy {analysis_seconds:.1f}s, "
        f"{frame_number} frames {time.perf_counter() - loop_started:.1f}s "
        f"(detect {detect_seconds:.1f}s: {face_calls} face / {yolo_calls} YOLO calls, stride {detect_stride})"
    )

    if ffmpeg_process.returncode != 0 or encoder_died:
        if encode_attempt.encoder == "nvenc":
            failure = stderr_output or f"exit code {ffmpeg_process.returncode}"
            reason = video_encoding.short_reason(failure)
            JOB_REPORTER.warning(
                f"GPU encoder failed after {frame_number} frames ({reason}); "
                "rendering the clip again with libx264.",
                category="render",
            )
            _remove_quietly(temp_video_output)
            if progress_callback:
                progress_callback(20.0, "GPU encoder failed - re-rendering on the CPU...")
            rendered = process_video_to_vertical(
                input_video, final_output_video, progress_callback,
                aspect_ratio=aspect_ratio, layout_style=layout_style, video_encoder="x264",
                _reuse_analysis={"scenes": scenes, "fps": fps, "scene_decisions": scene_decisions},
                layout_record=layout_record,
            )
            if rendered:
                # Only now is it clear the GPU, not the clip, was the problem.
                video_encoding.note_nvenc_failure(failure)
            return rendered
        print("\n   ❌ FFmpeg frame processing failed.")
        print("   Stderr:", stderr_output)
        return False
    if encode_attempt.encoder == "nvenc":
        video_encoding.note_nvenc_success()
    print(f"   🎞️ Reframe encode: {encode_attempt.label}, frames + encode {time.monotonic() - encode_started:.1f}s")

    print("\n   🔊 Step 5: Extracting audio...")
    if progress_callback:
        progress_callback(92.0, "Extracting audio...")
    extract_audio_track(input_video, temp_audio_output, warn=JOB_REPORTER.warning)

    print("\n   ✨ Step 6: Merging...")
    if progress_callback:
        progress_callback(97.0, "Merging output...")
    if os.path.exists(temp_audio_output):
        merge_command = [
            'ffmpeg', '-y', '-i', temp_video_output, '-i', temp_audio_output,
            '-c:v', 'copy', '-c:a', 'copy', '-movflags', '+faststart', final_output_video
        ]
    else:
         merge_command = [
            'ffmpeg', '-y', '-i', temp_video_output,
            '-c:v', 'copy', '-movflags', '+faststart', final_output_video
        ]
        
    try:
        subprocess.run(merge_command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=1800)
        print(f"   ✅ Clip saved to {final_output_video}")
        if progress_callback:
            progress_callback(100.0, f"Saved {os.path.basename(final_output_video)}")
    except subprocess.TimeoutExpired:
        print("\n   ❌ Final merge timed out after 1800s.")
        return False
    except subprocess.CalledProcessError as e:
        print("\n   ❌ Final merge failed.")
        print("   Stderr:", e.stderr.decode())
        return False

    # Clean up temp files
    if os.path.exists(temp_video_output): os.remove(temp_video_output)
    if os.path.exists(temp_audio_output): os.remove(temp_audio_output)

    if layout_record is not None:
        # What the frame loop above actually drew, for caption placement.
        # The clip is finished; a failure here only loses the timeline.
        try:
            layout_record["fps"] = fps_value
            layout_record["segments"] = caption_placement.build_layout_timeline(
                scene_boundaries, scene_strategies, scene_split_centers,
                stacked=(OUTPUT_HEIGHT > OUTPUT_WIDTH), fps=fps_value,
                frames_rendered=frame_number, face_samples=face_samples,
            )
        except Exception as exc:
            print(f"⚠️ Could not build the layout timeline: {exc}")
            layout_record.pop("segments", None)
    
    return True

WHISPER_MODEL_DOWNLOAD_TIMEOUT_SECONDS = 4 * 3600


def _prefetch_whisper_model(reporter, model_size):
    """Download the GPU Whisper model under its own deadline.

    The first run fetches ~1.6 GB without progress events; on a slow link
    that alone can outlast the transcription deadline. A failure is left to
    run_whisper, which then skips a second download and transcribes on the
    CPU. Returns False when the model could not be fetched.
    """
    download = {}
    ok = True
    try:
        with reporter.operation(
            "whisper model download",
            timeout_seconds=WHISPER_MODEL_DOWNLOAD_TIMEOUT_SECONDS,
            message=f"Checking the Whisper model {model_size}...",
            category="transcribe",
        ):
            whisper_runtime.ensure_model(
                model_size,
                on_status=lambda message: reporter.heartbeat(message, force=True, category="transcribe"),
                report=download,
            )
    except Exception as exc:
        ok = False
        print(f"   ⚠️ Whisper model download failed ({exc}); transcription will fall back to the CPU.")
    if download.get("downloaded"):
        excluded = set(getattr(reporter, "stats_excluded_phases", ()) or ())
        reporter.stats_excluded_phases = excluded | {"transcribe"}
    return ok


def transcribe_video(video_path, video_duration=None, allow_gpu_download=True):
    print("🎙️  Transcribing video with Faster-Whisper...")
    from subtitles import WHISPER_TRANSCRIBE_PARAMS, merge_continuation_words

    state = {"last_emit": time.time(), "last_bucket": -1, "label": "Transcribing audio"}

    def on_segment(segment, _info):
        if not video_duration:
            return
        progress_percent = min(100.0, (float(segment.end) / max(video_duration, 1.0)) * 100.0)
        bucket = int(progress_percent // 2)
        if time.time() - state["last_emit"] >= 1.0 or bucket != state["last_bucket"]:
            JOB_REPORTER.progress(
                progress_percent,
                message=f"{state['label']}... {progress_percent:.1f}%",
                important=bucket % 5 == 0,
                category="transcribe",
            )
            state["last_emit"] = time.time()
            state["last_bucket"] = bucket

    def exclude_from_stats():
        excluded = set(getattr(JOB_REPORTER, "stats_excluded_phases", ()) or ())
        JOB_REPORTER.stats_excluded_phases = excluded | {"transcribe"}

    def on_restart(reason, cpu_cfg):
        # A mixed GPU+CPU duration must never be learned as a GPU or CPU rate.
        exclude_from_stats()
        # The rest of the phase runs on the CPU: use the CPU history and do
        # not count the failed GPU time into the measured pace.
        variants = getattr(JOB_REPORTER, "phase_cost_variant", None)
        if isinstance(variants, dict):
            variants["transcribe"] = "cpu"
        restart_pace = getattr(JOB_REPORTER, "restart_phase_pace", None)
        if restart_pace:
            restart_pace()
        JOB_REPORTER.warning(
            f"GPU transcription failed ({reason}). Restarting on CPU with Whisper "
            f"{cpu_cfg['model_size']}; this takes longer.",
            category="transcribe",
        )
        state.update(last_bucket=-1, label="Transcribing audio on CPU")
        if video_duration:
            JOB_REPORTER.progress(
                0.0, message="Transcribing audio on CPU... 0.0%", important=True, category="transcribe",
            )

    def on_status(message):
        print(f"   {message}")
        heartbeat = getattr(JOB_REPORTER, "heartbeat", None)
        if heartbeat:
            heartbeat(message, force=True, category="transcribe")

    def on_wait(seconds_left):
        # The slot wait is bounded by WHISPER_GPU_WAIT_SECONDS, so it is
        # progress for the stall monitor, not a frozen transcription.
        message = f"Waiting for the GPU: another transcription is running (CPU fallback in {seconds_left}s)"
        print(f"   {message}")
        heartbeat = getattr(JOB_REPORTER, "heartbeat", None)
        if heartbeat:
            heartbeat(message, force=True, counts_as_work=True, category="transcribe")

    segments, info, _cfg = whisper_runtime.run_whisper(
        video_path,
        WHISPER_TRANSCRIBE_PARAMS,
        on_segment=on_segment,
        on_restart=on_restart,
        on_status=on_status,
        on_wait=on_wait,
        allow_gpu_download=allow_gpu_download,
    )
    last_run = whisper_runtime.LAST_RUN
    if last_run.get("model_downloaded") or float(last_run.get("gpu_wait_seconds") or 0) > 5.0:
        # Download and slot-wait time are not transcription speed.
        exclude_from_stats()

    print(f"   Detected language '{info.language}' with probability {info.language_probability:.2f}")

    # Convert to openai-whisper compatible format
    transcript_segments = []
    full_text = ""

    for segment in segments:
        seg_dict = {
            'text': segment.text,
            'start': segment.start,
            'end': segment.end,
            'words': []
        }
        
        if segment.words:
            # Merge continuation fragments (tokens without a leading space belong
            # to the previous word) so compound words stay intact downstream.
            raw_words = [
                {
                    'word': word.word,
                    'start': word.start,
                    'end': word.end,
                    'probability': word.probability
                }
                for word in segment.words
            ]
            seg_dict['words'] = merge_continuation_words(raw_words)
        
        transcript_segments.append(seg_dict)
        full_text += segment.text + " "

    JOB_REPORTER.progress(100.0, message="Transcription complete.", important=True, category="transcribe")
    return {
        'text': full_text.strip(),
        'segments': transcript_segments,
        'language': info.language
    }


RESCUABLE_GEMINI_ERROR_TYPES = {
    "empty_response",
    "blocked_response",
    "invalid_response",
}


def _cost_from_worker_error(exc):
    if isinstance(exc, GeminiWorkerError):
        cost = exc.result.get("cost_analysis")
        return cost if isinstance(cost, dict) else None
    return None


def _rescue_gemini_windows(
    mode, batch_windows, *, video_duration, language, output_dir,
    video_title, batch_index, total_batches,
):
    """Retry a response-blocked batch one window at a time, once each.

    Formatting retries cannot repair a safety/empty-body response caused by a
    single window. Isolation keeps the other windows instead of dropping the
    whole batch, while the one-attempt bound prevents runaway API cost.
    """
    successes = []
    failures = []
    costs = []
    attempt_records = []
    for window in batch_windows:
        window_id = str(window.get("id") or "unknown")
        payload = {
            "video_duration": round(float(video_duration), 3),
            "language": language,
            "windows": [window],
        }
        print(f"🩹 Gemini {mode} rescue: {window_id}")
        try:
            result = _call_gemini_worker(
                mode,
                payload,
                output_dir=output_dir or ".",
                video_title=video_title or "analysis",
                strategy="structured-schema",
                batch_index=batch_index,
                total_batches=total_batches,
                attempt=1,
                artifact_suffix=f"rescue_{window_id}",
            )
            successes.append((window, result))
            cost = result.get("cost_analysis")
            if cost:
                costs.append(cost)
            attempt_records.append({
                "stage": mode,
                "batch": batch_index + 1,
                "window_id": window_id,
                "attempt": 1,
                "name": "single-window-rescue",
                "status": "success",
            })
        except Exception as exc:
            failures.append(window_id)
            cost = _cost_from_worker_error(exc)
            if cost:
                costs.append(cost)
            attempt_records.append({
                "stage": mode,
                "batch": batch_index + 1,
                "window_id": window_id,
                "attempt": 1,
                "name": "single-window-rescue",
                "status": "failed",
                "error": str(exc),
                "error_type": getattr(exc, "error_type", "worker_error"),
            })
    return successes, failures, costs, attempt_records


def _gemini_attempt_specs():
    return [
        {"name": "structured-schema", "strategy": "structured-schema"},
        {"name": "strict-json", "strategy": "strict-json"},
        {"name": "json-text-recovery", "strategy": "json-text-recovery"},
    ]


def _run_score_stage(windows, transcript_language, video_duration, output_dir, video_title):
    """Score transcript windows once for both Shorts and long-form planning."""
    attempt_specs = _gemini_attempt_specs()
    attempts = []
    all_costs = []
    scored_windows = []
    scored_input_ids = set()
    skipped_score_ids = set()
    total_score_batches = max(1, math.ceil(len(windows) / GEMINI_SCORE_BATCH_SIZE))
    score_rescue_calls_remaining = GEMINI_MAX_SCORE_RESCUE_CALLS
    rescue_budget_warning_emitted = False

    def rescue_missing_scores(batch_index, missing_windows):
        nonlocal score_rescue_calls_remaining, rescue_budget_warning_emitted
        if not missing_windows:
            return
        missing_windows = list(missing_windows)
        rescue_windows = missing_windows[:score_rescue_calls_remaining]
        unattempted_windows = missing_windows[len(rescue_windows):]
        score_rescue_calls_remaining -= len(rescue_windows)
        if unattempted_windows:
            skipped_score_ids.update(str(window.get("id")) for window in unattempted_windows)
            if not rescue_budget_warning_emitted:
                rescue_budget_warning_emitted = True
                JOB_REPORTER.warning(
                    "Score recovery reached its per-job limit of "
                    f"{GEMINI_MAX_SCORE_RESCUE_CALLS} individual request(s); "
                    "remaining windows will be recorded as skipped.",
                    category="gemini",
                )
        if not rescue_windows:
            return
        rescued, failed_ids, rescue_costs, rescue_attempts = _rescue_gemini_windows(
            "score",
            rescue_windows,
            video_duration=video_duration,
            language=transcript_language,
            output_dir=output_dir,
            video_title=video_title,
            batch_index=batch_index,
            total_batches=total_score_batches,
        )
        all_costs.extend(rescue_costs)
        attempts.extend(rescue_attempts)
        for window, worker_result in rescued:
            window_id = str(window.get("id"))
            try:
                normalized_scores = _normalize_scored_windows(
                    worker_result.get("payload", {}), video_duration,
                )
                aligned_scores, still_missing = _align_scores_to_input_windows(
                    normalized_scores, [window],
                )
            except Exception as exc:
                failed_ids.append(window_id)
                JOB_REPORTER.warning(
                    f"Rescued score window {window_id} returned invalid data: {exc}",
                    category="gemini",
                )
                continue
            if still_missing:
                failed_ids.append(window_id)
                JOB_REPORTER.warning(
                    f"Rescued score window {window_id} was omitted from Gemini's response.",
                    category="gemini",
                )
                continue
            scored_windows.extend(aligned_scores)
            scored_input_ids.add(window_id)
        skipped_score_ids.update(failed_ids)
        if failed_ids:
            JOB_REPORTER.warning(
                f"Score coverage incomplete: {len(set(failed_ids))} individual window(s) still failed "
                f"in batch {batch_index + 1}.",
                category="gemini",
            )

    for batch_index, batch_windows in _iter_batches(windows, GEMINI_SCORE_BATCH_SIZE):
        JOB_REPORTER.progress(
            (batch_index / max(total_score_batches, 1)) * 45.0,
            message=f"Scoring transcript windows... batch {batch_index + 1}/{total_score_batches}",
            important=True,
            category="analyze",
        )
        batch_payload = {
            "video_duration": round(float(video_duration), 3),
            "language": transcript_language,
            "windows": batch_windows,
        }
        batch_result = None
        last_error = None
        last_error_type = None
        for attempt_number, attempt in enumerate(attempt_specs[:GEMINI_MAX_ATTEMPTS], start=1):
            print(f"🤖  Gemini scoring attempt {attempt_number}/{GEMINI_MAX_ATTEMPTS}: batch {batch_index + 1}/{total_score_batches} ({attempt['name']})")
            try:
                worker_result = _call_gemini_worker(
                    "score",
                    batch_payload,
                    output_dir=output_dir or ".",
                    video_title=video_title or "analysis",
                    strategy=attempt["strategy"],
                    batch_index=batch_index,
                    total_batches=total_score_batches,
                    attempt=attempt_number,
                )
                batch_result = _normalize_scored_windows(worker_result.get("payload", {}), video_duration)
                cost_analysis = worker_result.get("cost_analysis")
                if cost_analysis:
                    all_costs.append(cost_analysis)
                attempts.append({
                    "stage": "score",
                    "batch": batch_index + 1,
                    "attempt": attempt_number,
                    "name": attempt["name"],
                    "status": "success",
                })
                break
            except Exception as exc:
                last_error = str(exc)
                last_error_type = getattr(exc, "error_type", "worker_error")
                failed_cost = _cost_from_worker_error(exc)
                if failed_cost:
                    all_costs.append(failed_cost)
                JOB_REPORTER.warning(
                    f"Gemini scoring attempt {attempt_number} failed for batch {batch_index + 1}/{total_score_batches}: {last_error}",
                    category="gemini",
                    attempt=attempt_number,
                )
                attempts.append({
                    "stage": "score",
                    "batch": batch_index + 1,
                    "attempt": attempt_number,
                    "name": attempt["name"],
                    "status": "failed",
                    "error": last_error,
                    "error_type": last_error_type,
                })
                if last_error_type in {"empty_response", "blocked_response"}:
                    break
                if last_error_type == "api_error" and attempt_number < GEMINI_MAX_ATTEMPTS:
                    time.sleep(min(10.0, float(2 ** attempt_number)))

        if batch_result is not None:
            aligned_scores, missing_windows = _align_scores_to_input_windows(
                batch_result, batch_windows,
            )
            scored_windows.extend(aligned_scores)
            scored_input_ids.update(str(item.get("id")) for item in aligned_scores)
            if missing_windows:
                JOB_REPORTER.warning(
                    f"Gemini omitted {len(missing_windows)} score window(s) in batch {batch_index + 1}; "
                    "attempting bounded individual recovery.",
                    category="gemini",
                )
                rescue_missing_scores(batch_index, missing_windows)
        elif last_error_type in RESCUABLE_GEMINI_ERROR_TYPES:
            JOB_REPORTER.warning(
                f"Attempting bounded one-window recovery for score batch "
                f"{batch_index + 1}/{total_score_batches}.",
                category="gemini",
            )
            rescue_missing_scores(batch_index, batch_windows)
        elif last_error:
            skipped_score_ids.update(str(window.get("id")) for window in batch_windows)
            JOB_REPORTER.warning(
                f"Skipping score batch {batch_index + 1}/{total_score_batches} after repeated Gemini failures.",
                category="gemini",
            )

    return scored_windows, scored_input_ids, skipped_score_ids, attempts, all_costs


# Detail windows already include 20s of padding; anything further out is not
# a boundary tweak but a clip from a different timeline.
DETAIL_WINDOW_TOLERANCE_SECONDS = 5.0


def _drop_clips_outside_windows(clips, windows, *, label):
    """Gemini sometimes answers with window-relative timestamps (0-30 instead
    of 3600-3630). Such clips would silently cut the wrong part of the source,
    so keep only clips that lie inside one of the windows they were asked
    about. Entries without parseable times are left for normalization."""
    ranges = []
    for window in windows:
        try:
            ranges.append((float(window["start"]), float(window["end"])))
        except (KeyError, TypeError, ValueError):
            continue
    if not ranges:
        return list(clips)
    # Neighbouring detail windows overlap through their padding; a clip that
    # spans such a boundary is still inside the analyzed material.
    ranges.sort()
    merged = []
    for window_start, window_end in ranges:
        if merged and window_start <= merged[-1][1] + DETAIL_WINDOW_TOLERANCE_SECONDS:
            merged[-1] = (merged[-1][0], max(merged[-1][1], window_end))
        else:
            merged.append((window_start, window_end))
    ranges = merged
    kept, dropped = [], []
    for clip in clips:
        try:
            start = float(clip.get("start"))
            end = float(clip.get("end"))
        except (AttributeError, TypeError, ValueError):
            kept.append(clip)
            continue
        inside = any(
            window_start - DETAIL_WINDOW_TOLERANCE_SECONDS <= start
            and end <= window_end + DETAIL_WINDOW_TOLERANCE_SECONDS
            for window_start, window_end in ranges
        )
        (kept if inside else dropped).append(clip)
    if dropped:
        JOB_REPORTER.warning(
            f"Dropped {len(dropped)} clip(s) from {label}: timestamps "
            f"{[(c.get('start'), c.get('end')) for c in dropped]} lie outside the analyzed window(s) "
            f"{[(round(s, 1), round(e, 1)) for s, e in ranges]}.",
            category="gemini",
        )
    return kept


def _report_shorts_analysis_failure(error_message, *, defer_terminal_error=False):
    """Report a Shorts failure without prematurely failing an Auto job."""
    if defer_terminal_error:
        JOB_REPORTER.warning(
            error_message,
            category="analyze",
            recoverable=True,
        )
    else:
        JOB_REPORTER.error(error_message)


def get_viral_clips(
    transcript_result,
    video_duration,
    output_dir=None,
    video_title=None,
    *,
    defer_terminal_error=False,
    search=None,
    cached_scores=None,
):
    print("🤖  Analyzing with Gemini...")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        error_message = "GEMINI_API_KEY not found in environment variables."
        print(f"❌ Error: {error_message}")
        _report_shorts_analysis_failure(
            error_message,
            defer_terminal_error=defer_terminal_error,
        )
        return {
            "clips_data": None,
            "error": error_message,
            "attempts": [],
            "cost_analysis": None,
        }

    if not os.path.exists(GEMINI_WORKER_SCRIPT):
        error_message = f"Gemini worker script not found: {GEMINI_WORKER_SCRIPT}"
        print(f"❌ Error: {error_message}")
        _report_shorts_analysis_failure(
            error_message,
            defer_terminal_error=defer_terminal_error,
        )
        return {
            "clips_data": None,
            "error": error_message,
            "attempts": [],
            "cost_analysis": None,
        }

    print(f"🤖  Initializing Gemini with model: {GEMINI_ANALYSIS_MODEL}")

    words = _extract_words_for_analysis(transcript_result)
    transcript_language = str(transcript_result.get("language") or "unknown")
    windows = _build_transcript_windows(transcript_result, video_duration)
    if output_dir and video_title:
        _save_json_checkpoint(output_dir, video_title, "analysis_windows", {"windows": windows})

    attempt_specs = _gemini_attempt_specs()
    # Only reuse a score for exactly the same window and transcript. A
    # remapped long edit has its own timeline and must be scored separately.
    reused = []
    if search is not None and cached_scores and cached_scores.get("windows") == windows:
        reused = cached_scores.get("scored_windows") or []
    reused_ids = {row["id"] for row in reused}
    pending = [w for w in windows if w["id"] not in reused_ids]
    if pending:
        scored_windows, scored_input_ids, skipped_score_ids, attempts, all_costs = _run_score_stage(
            pending, transcript_language, video_duration, output_dir, video_title,
        )
    else:
        scored_windows, scored_input_ids, skipped_score_ids, attempts, all_costs = [], set(), set(), [], []
    if reused:
        scored_windows = reused + scored_windows
        scored_input_ids.update(reused_ids)
        JOB_REPORTER.progress(45, message=f"Reused {len(reused_ids)} saved scores from the source.")

    if not scored_windows:
        error_message = "Gemini could not score any transcript windows."
        print(f"❌ Gemini Error: {error_message}")
        _report_shorts_analysis_failure(
            error_message,
            defer_terminal_error=defer_terminal_error,
        )
        return {
            "clips_data": None,
            "error": error_message,
            "attempts": attempts,
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": {
                "score_windows_total": len(windows),
                "score_windows_processed": len(scored_input_ids),
                "score_windows_skipped": sorted(skipped_score_ids),
                "detail_windows_total": 0,
                "detail_windows_processed": 0,
                "detail_windows_skipped": [],
            },
            "windows": windows,
            "scored_windows": scored_windows,
        }

    by_id = {}
    for window in sorted(scored_windows, key=lambda item: item.get("score", 0), reverse=True):
        if window["id"] not in by_id:
            by_id[window["id"]] = window
    shortlist_limit, max_clips = _selection_limits(video_duration)
    shortlist_lookup = {window["id"]: window for window in windows}
    if search is not None:
        max_clips = min(search.count or 10, max_clips)
        if search.count:
            shortlist_limit = min(shortlist_limit, max_clips * 2 + 1)
        shortlisted = search.details(by_id.values(), shortlist_lookup, words, shortlist_limit)
        if not shortlisted:
            raise ValueError("No unused speech fits this length. Try another source or length.")
    else:
        shortlisted = list(by_id.values())[:shortlist_limit]
    if output_dir and video_title:
        _save_json_checkpoint(output_dir, video_title, "analysis_shortlist", {
            "windows": shortlisted,
            "shortlist_limit": shortlist_limit,
            "max_clips": max_clips,
            "long_video_policy": float(video_duration) >= GEMINI_LONG_VIDEO_SECONDS,
        })

    detailed_windows = list(shortlisted) if search is not None else []
    for item in ([] if search is not None else shortlisted):
        full_window = shortlist_lookup.get(item["id"], item)
        detail_start = max(0.0, float(full_window["start"]) - 20.0)
        detail_end = min(float(video_duration), float(full_window["end"]) + 20.0)
        detail_words = _extract_words_for_range(words, detail_start, detail_end)
        detailed_windows.append({
            "id": full_window["id"],
            "start": detail_start,
            "end": detail_end,
            "candidate_score": item.get("score", 0),
            "text": _extract_text_for_range(transcript_result, detail_start, detail_end),
            "words": detail_words,
        })

    collected_clips = []
    detailed_input_ids = set()
    skipped_detail_ids = set()
    total_detail_batches = max(1, math.ceil(len(detailed_windows) / GEMINI_DETAIL_BATCH_SIZE))
    for batch_index, batch_windows in _iter_batches(detailed_windows, GEMINI_DETAIL_BATCH_SIZE):
        batch_progress = 45.0 + ((batch_index / max(total_detail_batches, 1)) * 45.0)
        JOB_REPORTER.progress(
            batch_progress,
            message=f"Detail-analyzing shortlisted windows... batch {batch_index + 1}/{total_detail_batches}",
            important=True,
            category="analyze",
        )
        batch_payload = {
            "video_duration": round(float(video_duration), 3),
            "language": transcript_language,
            "windows": batch_windows,
        }
        batch_result = None
        last_error = None
        last_error_type = None
        for attempt_number, attempt in enumerate(attempt_specs[:GEMINI_MAX_ATTEMPTS], start=1):
            print(f"🤖  Gemini detail attempt {attempt_number}/{GEMINI_MAX_ATTEMPTS}: batch {batch_index + 1}/{total_detail_batches} ({attempt['name']})")
            try:
                worker_result = _call_gemini_worker(
                    "detail",
                    batch_payload,
                    output_dir=output_dir or ".",
                    video_title=video_title or "analysis",
                    strategy=attempt["strategy"],
                    batch_index=batch_index,
                    total_batches=total_detail_batches,
                    attempt=attempt_number,
                )
                batch_result = worker_result.get("payload", {})
                cost_analysis = worker_result.get("cost_analysis")
                if cost_analysis:
                    all_costs.append(cost_analysis)
                attempts.append({
                    "stage": "detail",
                    "batch": batch_index + 1,
                    "attempt": attempt_number,
                    "name": attempt["name"],
                    "status": "success",
                })
                break
            except Exception as e:
                last_error = str(e)
                last_error_type = getattr(e, "error_type", "worker_error")
                failed_cost = _cost_from_worker_error(e)
                if failed_cost:
                    all_costs.append(failed_cost)
                JOB_REPORTER.warning(
                    f"Gemini detail attempt {attempt_number} failed for batch {batch_index + 1}/{total_detail_batches}: {last_error}",
                    category="gemini",
                    attempt=attempt_number,
                )
                attempts.append({
                    "stage": "detail",
                    "batch": batch_index + 1,
                    "attempt": attempt_number,
                    "name": attempt["name"],
                    "status": "failed",
                    "error": last_error,
                    "error_type": last_error_type,
                })
                if last_error_type in {"empty_response", "blocked_response"}:
                    break
                if last_error_type == "api_error" and attempt_number < GEMINI_MAX_ATTEMPTS:
                    time.sleep(min(10.0, float(2 ** attempt_number)))
        if batch_result is not None and isinstance(batch_result.get("shorts"), list):
            detailed_input_ids.update(str(window.get("id")) for window in batch_windows)
            collected_clips.extend(_drop_clips_outside_windows(
                batch_result["shorts"], batch_windows,
                label=f"detail batch {batch_index + 1}/{total_detail_batches}",
            ))
        elif last_error_type in RESCUABLE_GEMINI_ERROR_TYPES:
            JOB_REPORTER.warning(
                f"Recovering detail batch {batch_index + 1}/{total_detail_batches} one window at a time.",
                category="gemini",
            )
            rescued, failed_ids, rescue_costs, rescue_attempts = _rescue_gemini_windows(
                "detail",
                batch_windows,
                video_duration=video_duration,
                language=transcript_language,
                output_dir=output_dir,
                video_title=video_title,
                batch_index=batch_index,
                total_batches=total_detail_batches,
            )
            all_costs.extend(rescue_costs)
            attempts.extend(rescue_attempts)
            for window, worker_result in rescued:
                payload = worker_result.get("payload") or {}
                if isinstance(payload.get("shorts"), list):
                    collected_clips.extend(_drop_clips_outside_windows(
                        payload["shorts"], [window],
                        label=f"rescued window {window.get('id')}",
                    ))
                    detailed_input_ids.add(str(window.get("id")))
                else:
                    failed_ids.append(str(window.get("id")))
            skipped_detail_ids.update(failed_ids)
            if failed_ids:
                JOB_REPORTER.warning(
                    f"Detail coverage incomplete: {len(failed_ids)} individual window(s) still failed in batch {batch_index + 1}.",
                    category="gemini",
                )
        elif last_error:
            skipped_detail_ids.update(str(window.get("id")) for window in batch_windows)
            JOB_REPORTER.warning(
                f"Skipping detail batch {batch_index + 1}/{total_detail_batches} after repeated Gemini failures.",
                category="gemini",
            )

    if not collected_clips:
        error_message = "Gemini did not produce any valid clips from the shortlisted windows."
        print(f"❌ Gemini Error: {error_message}")
        _report_shorts_analysis_failure(
            error_message,
            defer_terminal_error=defer_terminal_error,
        )
        return {
            "clips_data": None,
            "error": error_message,
            "attempts": attempts,
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": {
                "score_windows_total": len(windows),
                "score_windows_processed": len(scored_input_ids),
                "score_windows_skipped": sorted(skipped_score_ids),
                "detail_windows_total": len(detailed_windows),
                "detail_windows_processed": len(detailed_input_ids),
                "detail_windows_skipped": sorted(skipped_detail_ids),
            },
            "windows": windows,
            "scored_windows": scored_windows,
        }

    cost_analysis = _merge_cost_analyses(all_costs)
    analysis_coverage = {
        "score_windows_total": len(windows),
        "score_windows_processed": len(scored_input_ids),
        "score_windows_skipped": sorted(skipped_score_ids),
        "detail_windows_total": len(detailed_windows),
        "detail_windows_processed": len(detailed_input_ids),
        "detail_windows_skipped": sorted(skipped_detail_ids),
    }
    try:
        normalized_payload = _normalize_shorts_payload(
            {"shorts": collected_clips}, video_duration, words=words,
            max_clips=max_clips, search=search, detail_windows=detailed_windows,
        )
    except (TypeError, ValueError, OverflowError) as exc:
        error_message = f"Gemini clips failed validation: {exc}"
        print(f"❌ Gemini Error: {error_message}")
        attempts.append({
            "stage": "normalize",
            "status": "failed",
            "error": str(exc),
        })
        _report_shorts_analysis_failure(
            error_message,
            defer_terminal_error=defer_terminal_error,
        )
        return {
            "clips_data": None,
            "error": error_message,
            "attempts": attempts,
            "cost_analysis": cost_analysis,
            "analysis_coverage": analysis_coverage,
            "windows": windows,
            "scored_windows": scored_windows,
        }
    normalized_payload["analysis_coverage"] = analysis_coverage
    if cost_analysis:
        normalized_payload["cost_analysis"] = cost_analysis
    JOB_REPORTER.progress(
        95.0,
        message=f"Gemini analysis complete. Found {len(normalized_payload['shorts'])} candidate clips.",
        important=True,
        category="analyze",
        analysis_coverage=analysis_coverage,
    )
    return {
        "clips_data": normalized_payload,
        "error": None,
        "attempts": attempts,
        "cost_analysis": cost_analysis,
        "analysis_coverage": analysis_coverage,
        "windows": windows,
        "scored_windows": scored_windows,
    }


def _plan_without_verdict(plan):
    if not isinstance(plan, dict):
        return plan
    return {key: value for key, value in plan.items() if key != "viable"}


def _longform_target_range(video_duration):
    duration = max(0.0, float(video_duration))
    target_max = min(float(LONGFORM_TARGET_MAX_SECONDS), duration)
    target_min = min(float(LONGFORM_TARGET_MIN_SECONDS), target_max)
    target_min = max(0.0, target_min)
    return round(target_min, 3), round(target_max, 3), []


def _validate_longform_source_duration(video_type, duration):
    if video_type == "long" and float(duration) <= 0:
        raise RuntimeError(
            "Long Video could not determine the source duration with OpenCV or ffprobe."
        )
    if video_type == "long" and float(duration) < LONGFORM_HARD_MIN_SOURCE_SECONDS:
        raise RuntimeError(
            f"Long Video needs at least {int(LONGFORM_HARD_MIN_SOURCE_SECONDS)} seconds of source material "
            f"(received {int(duration)}s)."
        )


def _longform_analysis_coverage(
    windows,
    scored_windows,
    skipped_score_ids,
    *,
    plan_attempted,
    editorial_units=0,
    review_attempted=False,
    repair_attempted=False,
):
    scored_ids = {str(item.get("id")) for item in scored_windows or []}
    return {
        "score_windows_total": len(windows or []),
        "score_windows_processed": len(scored_ids),
        "score_windows_skipped": sorted(str(item) for item in (skipped_score_ids or [])),
        "longform_plan_attempted": bool(plan_attempted),
        "editorial_units": int(editorial_units),
        "longform_review_attempted": bool(review_attempted),
        "longform_repair_attempted": bool(repair_attempted),
    }


def get_longform_plan(
    transcript_result,
    video_duration,
    *,
    output_dir,
    video_title,
    windows=None,
    scored_windows=None,
):
    """Build, independently review, and quality-gate a Longform V2 edit."""
    transcript_language = str(transcript_result.get("language") or "unknown")
    windows = list(windows or _build_transcript_windows(transcript_result, video_duration))
    reused_scoring = scored_windows is not None
    scored_windows = list(scored_windows) if scored_windows is not None else None
    attempts = []
    all_costs = []
    skipped_score_ids = set()

    preflight_error = None
    if not os.getenv("GEMINI_API_KEY"):
        preflight_error = "GEMINI_API_KEY not found in environment variables."
    elif not os.path.exists(GEMINI_WORKER_SCRIPT):
        preflight_error = f"Gemini worker script not found: {GEMINI_WORKER_SCRIPT}"
    if preflight_error:
        available_scores = scored_windows or []
        return {
            "plan_data": None,
            "error": preflight_error,
            "attempts": attempts,
            "cost_analysis": None,
            "analysis_coverage": _longform_analysis_coverage(
                windows, available_scores, skipped_score_ids, plan_attempted=False,
            ),
            "windows": windows,
            "scored_windows": available_scores,
        }

    if scored_windows is None:
        scored_windows, _processed, skipped_score_ids, score_attempts, score_costs = _run_score_stage(
            windows, transcript_language, video_duration, output_dir, video_title,
        )
        attempts.extend(score_attempts)
        all_costs.extend(score_costs)
    _save_json_checkpoint(output_dir, video_title, "longform_scores", {
        "windows": windows,
        "scored_windows": scored_windows,
    })
    if not scored_windows:
        error_message = "Gemini could not score transcript windows for a long-form plan."
        return {
            "plan_data": None,
            "error": error_message,
            "attempts": attempts,
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": _longform_analysis_coverage(
                windows, scored_windows, skipped_score_ids, plan_attempted=False,
            ),
            "windows": windows,
            "scored_windows": scored_windows,
        }

    editorial_units = longform.build_editorial_units(
        transcript_result,
        video_duration,
        strong_pause_seconds=LONGFORM_STRONG_PAUSE_SECONDS,
        fallback_window_seconds=LONGFORM_PAUSE_FALLBACK_WINDOW_SECONDS,
        boundary_padding_seconds=LONGFORM_BOUNDARY_PADDING_SECONDS,
    )
    if not editorial_units:
        return {
            "plan_data": None,
            "error": "The transcript did not contain usable word or segment boundaries.",
            "attempts": attempts,
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": _longform_analysis_coverage(
                windows,
                scored_windows,
                skipped_score_ids,
                plan_attempted=False,
                editorial_units=0,
            ),
            "windows": windows,
            "scored_windows": scored_windows,
        }
    fingerprint = longform.transcript_fingerprint(editorial_units)
    planning_blocks = longform.build_planning_blocks(editorial_units, scored_windows)
    _save_json_checkpoint(output_dir, video_title, "longform_units_v2", {
        "planner_version": longform.PLANNER_VERSION,
        "transcript_fingerprint": fingerprint,
        "units": editorial_units,
        "blocks": planning_blocks,
    })

    target_min, target_max, _target_warnings = _longform_target_range(video_duration)
    plan_payload = {
        "video_duration": round(float(video_duration), 3),
        "language": transcript_language,
        "blocks": planning_blocks,
        "target_min_seconds": target_min,
        "target_max_seconds": target_max,
        "min_segment_seconds": LONGFORM_MIN_SEGMENT_SECONDS,
        "max_segment_seconds": LONGFORM_MAX_SEGMENT_SECONDS,
        "max_segments": LONGFORM_MAX_SEGMENTS,
        "max_chapters": LONGFORM_MAX_CHAPTERS,
        "min_chapters": LONGFORM_MIN_CHAPTERS,
        "cold_open_enabled": LONGFORM_COLD_OPEN,
        "cold_open_max_seconds": LONGFORM_COLD_OPEN_MAX_SECONDS,
    }
    plan_progress = 96.0 if reused_scoring else 55.0
    JOB_REPORTER.progress(
        plan_progress,
        message="Planning the strongest chronological topics with stable cut IDs...",
        important=True,
        category="analyze",
    )

    def call_stage(mode, payload, stage, *, artifact_suffix=None):
        last_error = None
        for attempt_number, attempt in enumerate(
            _gemini_attempt_specs()[:GEMINI_MAX_ATTEMPTS], start=1,
        ):
            try:
                worker_result = _call_gemini_worker(
                    mode,
                    payload,
                    output_dir=output_dir,
                    video_title=video_title,
                    strategy=attempt["strategy"],
                    batch_index=0,
                    total_batches=1,
                    attempt=attempt_number,
                    timeout_seconds=GEMINI_LONGFORM_TIMEOUT_SECONDS,
                    artifact_suffix=artifact_suffix,
                )
                cost = worker_result.get("cost_analysis")
                if cost:
                    all_costs.append(cost)
                stage_payload = worker_result.get("payload")
                if not isinstance(stage_payload, dict):
                    raise ValueError(f"Gemini {stage} returned a non-object JSON payload.")
                attempts.append({
                    "stage": stage,
                    "attempt": attempt_number,
                    "name": attempt["name"],
                    "status": "success",
                })
                return stage_payload, None
            except Exception as exc:
                last_error = str(exc)
                cost = _cost_from_worker_error(exc)
                if cost:
                    all_costs.append(cost)
                attempts.append({
                    "stage": stage,
                    "attempt": attempt_number,
                    "name": attempt["name"],
                    "status": "failed",
                    "error": last_error,
                    "error_type": getattr(exc, "error_type", "worker_error"),
                })
                JOB_REPORTER.warning(
                    f"Gemini {stage} attempt {attempt_number} failed: {last_error}",
                    category="gemini",
                    attempt=attempt_number,
                )
        return None, last_error or f"Gemini {stage} did not return usable JSON."

    raw_plan, plan_error = call_stage(
        "longform_plan_v2", plan_payload, "longform_plan_v2", artifact_suffix="draft",
    )
    if raw_plan is None:
        return {
            "plan_data": None,
            "error": plan_error,
            "attempts": attempts,
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": _longform_analysis_coverage(
                windows,
                scored_windows,
                skipped_score_ids,
                plan_attempted=True,
                editorial_units=len(editorial_units),
            ),
            "windows": windows,
            "scored_windows": scored_windows,
        }

    model_raw_plan = raw_plan
    raw_plan, chronology_protected_chapter_ids = longform.order_unit_plan_chronologically(
        raw_plan,
        editorial_units,
    )
    chronology_normalized = longform.plan_selection_signature(model_raw_plan) != longform.plan_selection_signature(raw_plan)

    try:
        draft = longform.resolve_unit_plan(
            raw_plan,
            editorial_units,
            min_output_seconds=target_min,
            max_output_seconds=target_max,
            min_segment_seconds=LONGFORM_MIN_SEGMENT_SECONDS,
            max_segment_seconds=LONGFORM_MAX_SEGMENT_SECONDS,
            max_chapters=LONGFORM_MAX_CHAPTERS,
            min_chapters=LONGFORM_MIN_CHAPTERS,
            max_segments=LONGFORM_MAX_SEGMENTS,
            cold_open_enabled=LONGFORM_COLD_OPEN,
            cold_open_max_seconds=LONGFORM_COLD_OPEN_MAX_SECONDS,
        )
    except Exception as exc:
        return {
            "plan_data": None,
            "error": f"Gemini's Longform V2 unit plan was invalid: {exc}",
            "attempts": attempts + [{"stage": "resolve_v2", "status": "failed", "error": str(exc)}],
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": _longform_analysis_coverage(
                windows,
                scored_windows,
                skipped_score_ids,
                plan_attempted=True,
                editorial_units=len(editorial_units),
            ),
            "windows": windows,
            "scored_windows": scored_windows,
        }

    _save_json_checkpoint(output_dir, video_title, "longform_draft_v2", {
        "planner_version": longform.PLANNER_VERSION,
        "transcript_fingerprint": fingerprint,
        "model_raw_plan": model_raw_plan,
        "raw_plan": raw_plan,
        "chronology_normalized": chronology_normalized,
        "chronology_protected_chapter_ids": sorted(chronology_protected_chapter_ids),
        "resolved_plan": draft,
    })
    if not draft.get("viable"):
        return {
            "plan_data": draft,
            "error": (
                f"Gemini found fewer than {target_min / 60:g} strong minutes "
                "for a polished long video."
            ),
            "attempts": attempts,
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": _longform_analysis_coverage(
                windows,
                scored_windows,
                skipped_score_ids,
                plan_attempted=True,
                editorial_units=len(editorial_units),
            ),
            "windows": windows,
            "scored_windows": scored_windows,
        }

    JOB_REPORTER.progress(
        98.0 if reused_scoring else 82.0,
        message="Independently reviewing every Long Video transition...",
        important=True,
        category="analyze",
    )

    anchor_review_context = longform.build_review_context(
        draft,
        editorial_units,
        neighbor_seconds=LONGFORM_REVIEW_BOUNDARY_WINDOW_SECONDS,
        max_neighbor_units=LONGFORM_REVIEW_BOUNDARY_MAX_UNITS,
    )
    anchor_boundary_neighborhoods = anchor_review_context.get("boundary_neighborhoods") or []
    anchor_neighborhoods_by_segment = {
        str(neighborhood.get("segment_id")): neighborhood
        for neighborhood in anchor_boundary_neighborhoods
        if isinstance(neighborhood, dict)
    }
    allowed_unit_ids_by_segment = {
        str(neighborhood.get("segment_id")): {
            "start": {
                str(unit.get("id"))
                for unit in neighborhood.get("start_candidate_units") or []
            },
            "end": {
                str(unit.get("id"))
                for unit in neighborhood.get("end_candidate_units") or []
            },
        }
        for neighborhood in anchor_boundary_neighborhoods
    }

    def review_once(
        current_raw_plan,
        current_plan,
        *,
        repair_required,
        repair_feedback,
        suffix,
        final_verification=False,
    ):
        review_context = longform.build_review_context(
            current_plan,
            editorial_units,
            neighbor_seconds=LONGFORM_REVIEW_BOUNDARY_WINDOW_SECONDS,
            max_neighbor_units=LONGFORM_REVIEW_BOUNDARY_MAX_UNITS,
        )
        # A failed first review must not widen its own authority for the repair
        # pass. Boundary choices stay anchored to the original draft's local
        # candidate lists, while current boundary IDs, assembled text, and joins
        # reflect the current edit.
        if not final_verification:
            constrained_neighborhoods = []
            for neighborhood in review_context.get("boundary_neighborhoods") or []:
                constrained = copy.deepcopy(neighborhood)
                anchor = anchor_neighborhoods_by_segment.get(
                    str(neighborhood.get("segment_id")),
                )
                constrained["start_candidate_units"] = copy.deepcopy(
                    anchor.get("start_candidate_units") or [] if anchor else [],
                )
                constrained["end_candidate_units"] = copy.deepcopy(
                    anchor.get("end_candidate_units") or [] if anchor else [],
                )
                constrained_neighborhoods.append(constrained)
            review_context["boundary_neighborhoods"] = constrained_neighborhoods
        review_payload = {
            "video_duration": round(float(video_duration), 3),
            "language": transcript_language,
            "target_min_seconds": target_min,
            "target_max_seconds": target_max,
            "min_segment_seconds": LONGFORM_MIN_SEGMENT_SECONDS,
            "max_segment_seconds": LONGFORM_MAX_SEGMENT_SECONDS,
            "max_segments": LONGFORM_MAX_SEGMENTS,
            "max_chapters": LONGFORM_MAX_CHAPTERS,
            "min_chapters": LONGFORM_MIN_CHAPTERS,
            "draft_plan": current_raw_plan,
            "review_context": review_context,
            "repair_required": bool(repair_required),
            "final_verification": bool(final_verification),
            "repair_feedback": list(repair_feedback or []),
        }
        review, error = call_stage(
            "longform_review",
            review_payload,
            (
                "longform_final_review"
                if final_verification
                else "longform_repair" if repair_required else "longform_review"
            ),
            artifact_suffix=suffix,
        )
        if review is None:
            return None, None, [error or "review_failed"]
        malformed_fields = [
            field
            for field in (
                "critical_issues",
                "dropped_chapter_ids",
                "boundary_reviews",
                "joins",
            )
            if not isinstance(review.get(field), list)
        ]
        for field in ("boundary_reviews", "joins"):
            items = review.get(field)
            if isinstance(items, list) and not all(isinstance(item, dict) for item in items):
                malformed_fields.append(field)
        if not isinstance(review.get("plan"), dict):
            malformed_fields.append("plan")
        if malformed_fields:
            return review, None, [
                f"invalid_review_payload:{field}"
                for field in dict.fromkeys(malformed_fields)
            ]
        verification_issues = []
        if final_verification:
            reviewed_plan = current_plan
            # The read-only critic may express its verdict via viable=false;
            # only changed IDs/boundaries/copy count as a mutation.
            if _plan_without_verdict(review.get("plan")) != _plan_without_verdict(current_raw_plan):
                verification_issues.append("final_review_mutated_plan")
        else:
            try:
                reviewed_raw_plan, _moved_ids = longform.order_unit_plan_chronologically(
                    review.get("plan"),
                    editorial_units,
                )
                review["plan"] = reviewed_raw_plan
                reviewed_plan = longform.resolve_unit_plan(
                    reviewed_raw_plan,
                    editorial_units,
                    min_output_seconds=target_min,
                    max_output_seconds=target_max,
                    min_segment_seconds=LONGFORM_MIN_SEGMENT_SECONDS,
                    max_segment_seconds=LONGFORM_MAX_SEGMENT_SECONDS,
                    max_chapters=LONGFORM_MAX_CHAPTERS,
                    min_chapters=LONGFORM_MIN_CHAPTERS,
                    max_segments=LONGFORM_MAX_SEGMENTS,
                    cold_open_enabled=LONGFORM_COLD_OPEN,
                    cold_open_max_seconds=LONGFORM_COLD_OPEN_MAX_SECONDS,
                    allowed_unit_ids_by_segment=allowed_unit_ids_by_segment,
                )
            except Exception as exc:
                return review, None, [f"invalid_reviewed_plan:{exc}"]
        gate_issues = longform.assess_editorial_quality(
            reviewed_plan,
            review,
            minimum_overall_score=LONGFORM_REVIEW_MIN_OVERALL_SCORE,
            minimum_join_score=LONGFORM_REVIEW_MIN_JOIN_SCORE,
            protected_chapter_ids=chronology_protected_chapter_ids,
        )
        gate_issues = list(dict.fromkeys(verification_issues + gate_issues))
        return review, reviewed_plan, gate_issues

    review, final_plan, gate_issues = review_once(
        raw_plan,
        draft,
        repair_required=False,
        repair_feedback=draft.get("validation_issues") or [],
        suffix="review",
    )
    _save_json_checkpoint(output_dir, video_title, "longform_review_v2", {
        "review": review,
        "gate_issues": gate_issues,
    })

    def review_state_is_usable(review_payload, resolved_plan, issues):
        avoidable_drop = any(
            str(issue).startswith("avoidable_chapter_drop:")
            for issue in issues or []
        )
        return (
            not avoidable_drop
            and isinstance(review_payload, dict)
            and isinstance(review_payload.get("plan"), dict)
            and isinstance(resolved_plan, dict)
            and bool(resolved_plan.get("viable"))
            and bool(resolved_plan.get("segments"))
        )

    repair_attempted = False
    repairs_used = 0
    final_verification_attempted = False
    verification_rounds = 0
    current_raw = raw_plan
    current_plan = draft
    if review_state_is_usable(review, final_plan, gate_issues):
        current_raw = review["plan"]
        current_plan = final_plan
    while True:
        # Spend the repair budget while the gate still reports issues.
        while gate_issues and repairs_used < LONGFORM_REVIEW_REPAIR_RETRIES:
            repairs_used += 1
            repair_attempted = True
            JOB_REPORTER.warning(
                "Long-form quality gate requested one focused Gemini repair pass.",
                category="analyze",
                gate_issues=gate_issues,
            )
            review, final_plan, gate_issues = review_once(
                current_raw,
                current_plan,
                repair_required=True,
                repair_feedback=gate_issues,
                suffix=f"repair_{repairs_used}",
            )
            _save_json_checkpoint(output_dir, video_title, f"longform_repair_v2_{repairs_used}", {
                "review": review,
                "gate_issues": gate_issues,
            })
            if review_state_is_usable(review, final_plan, gate_issues):
                current_raw = review["plan"]
                current_plan = final_plan
        if gate_issues or not repair_attempted or not isinstance(final_plan, dict):
            break
        # A repaired plan gets a fresh read-only critic pass. If that critic
        # rejects it and repair budget is left, its feedback drives one more
        # repair instead of failing a job that already cost an hour of
        # transcription.
        final_verification_attempted = True
        verification_rounds += 1
        JOB_REPORTER.progress(
            99.0 if reused_scoring else 94.0,
            message="Running a fresh read-only review of the repaired Long Video...",
            important=True,
            category="analyze",
        )
        review, final_plan, gate_issues = review_once(
            current_raw,
            current_plan,
            repair_required=False,
            repair_feedback=[],
            suffix="final_review" if verification_rounds == 1 else f"final_review_{verification_rounds}",
            final_verification=True,
        )
        _save_json_checkpoint(
            output_dir,
            video_title,
            "longform_final_review_v2" if verification_rounds == 1 else f"longform_final_review_v2_{verification_rounds}",
            {"review": review, "gate_issues": gate_issues},
        )
        if not gate_issues or repairs_used >= LONGFORM_REVIEW_REPAIR_RETRIES:
            break

    if gate_issues or not isinstance(final_plan, dict):
        rejected = dict(current_plan) if isinstance(current_plan, dict) else draft
        rejected["viable"] = False
        rejected["warnings"] = list(dict.fromkeys(
            list(rejected.get("warnings") or []) + ["editorial_quality_gate_failed"] + list(gate_issues or [])
        ))
        rejected["editorial_review"] = {
            "approved": False,
            "repair_attempted": repair_attempted,
            "final_verification_attempted": final_verification_attempted,
            "gate_issues": list(gate_issues or ["review_unavailable"]),
        }
        return {
            "plan_data": rejected,
            "error": "The Long Video still failed its editorial quality gate after repair.",
            "attempts": attempts,
            "cost_analysis": _merge_cost_analyses(all_costs),
            "analysis_coverage": _longform_analysis_coverage(
                windows,
                scored_windows,
                skipped_score_ids,
                plan_attempted=True,
                editorial_units=len(editorial_units),
                review_attempted=True,
                repair_attempted=repair_attempted,
            ),
            "windows": windows,
            "scored_windows": scored_windows,
        }

    final_plan["planner_version"] = longform.PLANNER_VERSION
    final_plan["quality_gate_version"] = longform.QUALITY_GATE_VERSION
    final_plan["transcript_fingerprint"] = fingerprint
    final_plan["viable"] = True
    final_plan["editorial_review"] = {
        "approved": True,
        "overall_score": int(review.get("overall_score", 0) or 0),
        "ending_complete": bool(review.get("ending_complete")),
        "joins": review.get("joins") or [],
        "critical_issues": review.get("critical_issues") or [],
        "repair_attempted": repair_attempted,
        "final_verification_attempted": final_verification_attempted,
        "boundary_reviews": review.get("boundary_reviews") or [],
    }
    original_chapter_ids = {
        str(chapter.get("id") or "")
        for chapter in raw_plan.get("chapters") or []
        if isinstance(chapter, dict)
    }
    retained_chapter_ids = {
        str(segment.get("chapter_id") or "")
        for segment in final_plan.get("segments") or []
        if segment.get("role") != "cold_open"
    }
    final_plan["dropped_topics"] = sorted(original_chapter_ids - retained_chapter_ids)
    final_plan["chronology_normalized"] = chronology_normalized
    cold_segments = [item for item in final_plan.get("segments", []) if item.get("role") == "cold_open"]
    final_plan["cold_open_replayed"] = bool(cold_segments and cold_segments[0].get("replay_in_body"))
    checkpoint = {
        "planner_version": longform.PLANNER_VERSION,
        "transcript_fingerprint": fingerprint,
        "plan_data": final_plan,
        "attempts": attempts,
        "cost_analysis": _merge_cost_analyses(all_costs),
    }
    _save_json_checkpoint(output_dir, video_title, "longform_plan_v2", checkpoint)
    JOB_REPORTER.progress(
        99.0 if reused_scoring else 95.0,
        message=f"Long Video passed editorial review at {final_plan['total_duration']:.0f}s.",
        important=True,
        category="analyze",
    )
    return {
        "plan_data": final_plan,
        "error": None,
        "attempts": attempts,
        "cost_analysis": _merge_cost_analyses(all_costs),
        "analysis_coverage": _longform_analysis_coverage(
            windows,
            scored_windows,
            skipped_score_ids,
            plan_attempted=True,
            editorial_units=len(editorial_units),
            review_attempted=True,
            repair_attempted=repair_attempted,
        ),
        "windows": windows,
        "scored_windows": scored_windows,
    }


def _render_shorts_clips(
    clips_data,
    input_video,
    output_dir,
    output_format,
    layout_style,
    *,
    video_title,
    weight_done_before=0.0,
    total_weight=None,
    completed_callback=None,
):
    """Render the legacy Shorts loop with optional combined-job weighting."""
    shorts = clips_data.get("shorts", [])
    total_clips = len(shorts)
    # A cut keeps the source size; NVENC rejects frames wider or taller than
    # 4096, and such a source must go straight to libx264.
    try:
        cut_width, cut_height = get_video_resolution(input_video)
    except Exception:
        cut_width = cut_height = None
    if not shorts:
        return 0.0
    clip_render_weights = [
        max(0.001, float(item["end"]) - float(item["start"]))
        for item in shorts
    ]
    shorts_weight = sum(clip_render_weights)
    combined_weight = float(total_weight) if total_weight is not None else shorts_weight
    combined_weight = max(0.001, combined_weight)
    if total_weight is None:
        JOB_REPORTER.set_output_seconds(shorts_weight)
    completed_render_weight = 0.0

    for i, clip in enumerate(shorts):
        start = clip["start"]
        end = clip["end"]
        print(f"\n🎬 Processing Clip {i + 1}: {start}s - {end}s")
        print(f"   Title: {clip.get('video_title_for_youtube_short', 'No Title')}")
        clip_filename = clip.get("output_filename", f"{video_title}_clip_{i + 1}.mp4")
        clip_temp_path = os.path.join(output_dir, f"temp_{clip_filename}")
        clip_final_path = os.path.join(output_dir, clip_filename)

        JOB_REPORTER.progress(
            ((float(weight_done_before) + completed_render_weight) / combined_weight) * 100.0,
            message=f"Preparing clip {i + 1}/{total_clips}",
            important=True,
            category="render",
        )
        def _build_cut(attempt, start=start, end=end, output_path=clip_temp_path):
            return video_encoding.clip_cut_command(
                input_video, start, end, output_path,
                video_args=attempt.video_args, input_args=attempt.input_args,
            )

        try:
            with JOB_REPORTER.operation(
                f"FFmpeg clip cut {i + 1}/{total_clips}",
                timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
                message=f"Cutting clip {i + 1}/{total_clips}.",
                category="render",
            ):
                # GPU decode + GPU encode, then GPU encode only, then libx264.
                video_encoding.run_encode(
                    _build_cut,
                    tier=video_encoding.HIGH,
                    label=f"Clip cut {i + 1}/{total_clips}",
                    output_path=clip_temp_path,
                    source=input_video,
                    gpu_frames=True,
                    width=cut_width or None,
                    height=cut_height or None,
                    warn=JOB_REPORTER.warning,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=BLOCKING_OPERATION_STALL_SECONDS,
                )
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                f"FFmpeg clip cut timed out after {BLOCKING_OPERATION_STALL_SECONDS}s for {clip_filename}"
            )

        current_render_weight = clip_render_weights[i]
        weight_before_clip = float(weight_done_before) + completed_render_weight

        def _clip_progress(inner_percent, message, clip_index=i, clip_count=total_clips):
            render_percent = (
                weight_before_clip + (current_render_weight * (inner_percent / 100.0))
            ) / combined_weight * 100.0
            JOB_REPORTER.progress(
                render_percent,
                message=f"Rendering clip {clip_index + 1}/{clip_count}: {message}",
                important=inner_percent >= 100.0,
                category="render",
            )

        with JOB_REPORTER.operation(
            f"clip render {i + 1}/{total_clips}",
            timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
            message=f"Rendering clip {i + 1}/{total_clips}.",
            category="render",
        ):
            success = _render_clip(
                clip_temp_path,
                clip_final_path,
                output_format=output_format,
                layout_style=layout_style,
                progress_callback=_clip_progress,
            )
        if not success:
            raise RuntimeError(f"Clip render failed for {clip_filename}")
        completed_render_weight += current_render_weight
        JOB_REPORTER.artifact(
            f"clip_{i + 1}", clip_final_path,
            message=f"Clip {i + 1} ready: {clip_final_path}",
        )
        if completed_callback:
            completed_callback(i, clip)
        if os.path.exists(clip_temp_path):
            os.remove(clip_temp_path)
    return shorts_weight


def _cleanup_render_temp_files(paths):
    """Remove known renderer scratch files without masking the render result."""
    for path in paths:
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def _run_checked_ffmpeg(command, *, label):
    try:
        subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
            timeout=BLOCKING_OPERATION_STALL_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{label} timed out after {BLOCKING_OPERATION_STALL_SECONDS}s") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or b"").decode(errors="replace")[-4000:]
        raise RuntimeError(f"{label} failed: {stderr}") from exc


def _find_local_scene_cut(input_video, window_start, window_end, target_time):
    """Inspect only a tiny safe pause window around one already-planned cut."""
    allowed_start = max(0.0, float(window_start))
    allowed_end = max(allowed_start, float(window_end))
    target = min(allowed_end, max(allowed_start, float(target_time)))
    max_window = float(LONGFORM_SCENE_SCAN_MAX_SECONDS)
    if max_window <= 0 or allowed_end - allowed_start < 0.04:
        return None

    half_window = max_window / 2.0
    scan_start = max(allowed_start, target - half_window)
    scan_end = min(allowed_end, scan_start + max_window)
    scan_start = max(allowed_start, scan_end - max_window)
    if scan_end - scan_start < 0.04:
        return None

    cap = cv2.VideoCapture(input_video)
    if not cap.isOpened():
        cap.release()
        return None
    try:
        fps = max(1.0, float(cap.get(cv2.CAP_PROP_FPS) or 0.0))
        cap.set(cv2.CAP_PROP_POS_MSEC, scan_start * 1000.0)
        previous = None
        best_score = -1.0
        best_time = None
        max_frames = max(2, int(math.ceil((scan_end - scan_start) * fps)) + 3)
        for _index in range(max_frames):
            frame_time = float(cap.get(cv2.CAP_PROP_POS_MSEC) or (scan_start * 1000.0)) / 1000.0
            if frame_time > scan_end + (1.0 / fps):
                break
            ok, frame = cap.read()
            if not ok:
                break
            if frame is None or not getattr(frame, "size", 0):
                continue
            height, width = frame.shape[:2]
            if width > 320:
                scaled_height = max(2, int(round(height * (320.0 / width))))
                frame = cv2.resize(frame, (320, scaled_height))
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if previous is not None:
                score = float(np.mean(cv2.absdiff(previous, gray)))
                if score > best_score:
                    best_score = score
                    best_time = frame_time
            previous = gray
        if best_time is not None and best_score >= float(LONGFORM_SCENE_CUT_THRESHOLD):
            return round(min(allowed_end, max(allowed_start, best_time)), 3)
        return None
    except Exception:
        return None
    finally:
        cap.release()


def _refine_longform_cut_plan(plan, input_video):
    """Align V2 speech-pause cuts to local source edits without a full scan."""
    original = copy.deepcopy(plan)
    refined = copy.deepcopy(plan)
    if int(refined.get("planner_version") or 0) != longform.PLANNER_VERSION:
        return refined
    cache = {}
    aligned_count = 0
    for segment in refined.get("segments") or []:
        alignment = {}
        for edge, window_key in (("start", "start_cut_window"), ("end", "end_cut_window")):
            window = segment.get(window_key)
            if not isinstance(window, list) or len(window) != 2:
                alignment[edge] = "speech_pause"
                continue
            allowed_start = float(window[0])
            allowed_end = float(window[1])
            target = float(segment.get(edge, allowed_start))
            cache_key = (
                round(allowed_start, 3), round(allowed_end, 3), round(target, 3),
            )
            if cache_key not in cache:
                cache[cache_key] = _find_local_scene_cut(
                    input_video, allowed_start, allowed_end, target,
                )
            scene_cut = cache[cache_key]
            if scene_cut is not None:
                segment[edge] = scene_cut
                alignment[edge] = "local_scene_cut"
                aligned_count += 1
            else:
                alignment[edge] = "speech_pause"
        segment["cut_alignment"] = alignment
    refined["total_duration"] = round(sum(
        max(0.0, float(item.get("end", 0)) - float(item.get("start", 0)))
        for item in refined.get("segments") or []
    ), 3)
    alignment_metadata = {
        "strategy": "bounded_per_cut_window",
        "max_window_seconds": float(LONGFORM_SCENE_SCAN_MAX_SECONDS),
        "aligned_edges": aligned_count,
        "inspected_edges": len(refined.get("segments") or []) * 2,
    }
    target_min = float(refined.get("target_min_seconds", LONGFORM_TARGET_MIN_SECONDS))
    target_max = float(refined.get("target_max_seconds", LONGFORM_TARGET_MAX_SECONDS))
    revert_reasons = []
    if refined["total_duration"] < target_min - 0.5:
        revert_reasons.append("adaptive_minimum")
    if refined["total_duration"] > target_max + 0.5:
        revert_reasons.append("adaptive_maximum")
    body_segments = []
    for segment in refined.get("segments") or []:
        segment_duration = float(segment.get("end", 0)) - float(segment.get("start", 0))
        if segment.get("role") == "cold_open":
            if segment_duration < 5.0 - 0.001 or segment_duration > LONGFORM_COLD_OPEN_MAX_SECONDS + 0.001:
                revert_reasons.append(f"cold_open_duration:{segment.get('segment_id')}")
        else:
            body_segments.append(segment)
            if (
                segment_duration < LONGFORM_MIN_SEGMENT_SECONDS - 0.001
                or segment_duration > LONGFORM_MAX_SEGMENT_SECONDS + 0.001
            ):
                revert_reasons.append(f"segment_duration:{segment.get('segment_id')}")
    for previous, current in zip(body_segments, body_segments[1:]):
        if float(current.get("start", 0)) < float(previous.get("end", 0)) - 0.001:
            revert_reasons.append(
                f"source_overlap:{previous.get('segment_id')}->{current.get('segment_id')}"
            )

    if revert_reasons:
        for segment in original.get("segments") or []:
            segment["cut_alignment"] = {"start": "speech_pause", "end": "speech_pause"}
        original["total_duration"] = round(sum(
            max(0.0, float(item.get("end", 0)) - float(item.get("start", 0)))
            for item in original.get("segments") or []
        ), 3)
        alignment_metadata.update({
            "aligned_edges": 0,
            "attempted_aligned_edges": aligned_count,
            "reverted_for_duration": any(
                reason in {"adaptive_minimum", "adaptive_maximum"}
                for reason in revert_reasons
            ),
            "reverted_for_safety": True,
            "revert_reasons": list(dict.fromkeys(revert_reasons)),
        })
        original["local_scene_alignment"] = alignment_metadata
        return original
    alignment_metadata["reverted_for_duration"] = False
    alignment_metadata["reverted_for_safety"] = False
    refined["local_scene_alignment"] = alignment_metadata
    return refined


def _render_longform_video(
    plan,
    input_video,
    output_dir,
    video_title,
    *,
    weight_done_before=0.0,
    total_weight=None,
):
    segments = list(plan.get("segments") or [])
    if not segments:
        raise RuntimeError("Long-form plan has no renderable segments.")
    long_weight = max(0.001, float(plan.get("total_duration") or sum(
        float(item["end"]) - float(item["start"]) for item in segments
    )))
    combined_weight = max(0.001, float(total_weight) if total_weight is not None else long_weight)
    if total_weight is None:
        JOB_REPORTER.set_output_seconds(long_weight)

    try:
        source_width, source_height = get_video_resolution(input_video)
    except Exception:
        source_width, source_height = 0, 0
    filter_complex = None
    if longform.needs_16_9_canvas(source_width, source_height):
        filter_complex = longform.blurred_16_9_filter(
            LONGFORM_CANVAS_WIDTH, LONGFORM_CANVAS_HEIGHT, blur_downscale=LONGFORM_BLUR_DOWNSCALE,
        )
        print(
            f"🖼️  Long-form source is {source_width}x{source_height}; "
            f"fitting it into a {LONGFORM_CANVAS_WIDTH}x{LONGFORM_CANVAS_HEIGHT} 16:9 canvas."
        )
    else:
        print(f"🖼️  Long-form source is already 16:9 ({source_width}x{source_height}).")

    temp_segments = [
        os.path.join(output_dir, f"temp_{video_title}_long_seg_{index:03d}.mp4")
        for index in range(1, len(segments) + 1)
    ]
    manifest_path = os.path.join(output_dir, f"temp_{video_title}_long_concat.txt")
    joined_path = os.path.join(output_dir, f"temp_{video_title}_long_joined.mp4")
    final_path = os.path.join(output_dir, f"{video_title}_long_1.mp4")
    # One encoder for every segment: the join stream-copies the video, and
    # mixed NVENC/libx264 segments (different SPS/PPS) would break the file.
    # A failure therefore re-encodes ALL segments with the next attempt.
    # NVENC's size check needs the encoded size: the canvas when one is used.
    encode_width, encode_height = (
        (LONGFORM_CANVAS_WIDTH, LONGFORM_CANVAS_HEIGHT) if filter_complex else (source_width, source_height)
    )
    attempts = video_encoding.encode_attempts(
        video_encoding.HIGH, source=input_video, gpu_frames=False,
        width=encode_width or None, height=encode_height or None,
    )
    def encode_segment(index, segment, segment_path, attempt):
        command = longform.segment_cut_command(
            input_video,
            segment["start"],
            segment["end"],
            segment_path,
            fade_seconds=LONGFORM_AUDIO_FADE_SECONDS,
            filter_complex=filter_complex,
            video_args=attempt.video_args,
            input_args=attempt.input_args,
        )
        with JOB_REPORTER.operation(
            f"FFmpeg long-form cut {index}/{len(segments)}",
            timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
            message=f"Encoding long-form segment {index}/{len(segments)}.",
            category="render",
        ):
            _run_checked_ffmpeg(command, label=f"Long-form segment {index}")
        if attempt.encoder == "nvenc" and _file_size(segment_path) < 1024:
            # NVENC can exit 0 with nothing written; the join must not get it.
            raise RuntimeError(f"Long-form segment {index} is empty after {attempt.label}")

    def timed_out(exc):
        # A file name or a CUDA message can contain "timed out"; only a real
        # subprocess timeout must skip the remaining attempts.
        return isinstance(exc.__cause__, subprocess.TimeoutExpired)

    attempt_index = 0
    while True:
        attempt = attempts[attempt_index]
        completed = 0.0
        try:
            for index, (segment, segment_path) in enumerate(zip(segments, temp_segments), start=1):
                segment_duration = max(0.001, float(segment["end"]) - float(segment["start"]))
                progress = float(weight_done_before) + (completed * 0.90)
                JOB_REPORTER.progress(
                    (progress / combined_weight) * 100.0,
                    message=f"Cutting long-form segment {index}/{len(segments)}",
                    important=True,
                    category="render",
                )
                encode_segment(index, segment, segment_path, attempt)
                completed += segment_duration
        except RuntimeError as exc:
            if attempt_index == len(attempts) - 1 or timed_out(exc):
                raise
            # Try the failing segment alone with the next attempts first. If
            # none can encode it, the source or the disk is the problem, and
            # re-encoding every segment again would only waste render time.
            failed = [(attempt, exc)]
            next_index = None
            for probe_index in range(attempt_index + 1, len(attempts)):
                try:
                    encode_segment(index, segment, segment_path, attempts[probe_index])
                except RuntimeError as probe_exc:
                    if probe_index == len(attempts) - 1 or timed_out(probe_exc):
                        raise
                    failed.append((attempts[probe_index], probe_exc))
                    continue
                next_index = probe_index
                break
            for failed_attempt, failed_exc in failed:
                if failed_attempt.input_args:
                    video_encoding.mark_source_cpu_decode(input_video)
                else:
                    video_encoding.note_nvenc_failure(str(failed_exc))
            JOB_REPORTER.warning(
                f"Long-form segment {index} failed with {attempt.label} "
                f"({video_encoding.short_reason(str(exc))}); re-encoding every segment with "
                f"{attempts[next_index].label} so the join stays valid.",
                category="render",
            )
            _cleanup_render_temp_files(temp_segments)
            attempt_index = next_index
            continue
        if attempt.encoder == "nvenc":
            video_encoding.note_nvenc_success()
        print(f"   🎞️ Long-form segments encoded with {attempt.label}")
        break

    _save_text_file(manifest_path, longform.concat_manifest_text(temp_segments))
    JOB_REPORTER.progress(
        ((float(weight_done_before) + long_weight * 0.90) / combined_weight) * 100.0,
        message="Joining long-form segments...",
        important=True,
        category="render",
    )
    with JOB_REPORTER.operation(
        "FFmpeg long-form concat",
        timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
        message="Joining long-form segments.",
        category="render",
    ):
        _run_checked_ffmpeg(
            longform.concat_command(manifest_path, joined_path),
            label="Long-form concat",
        )

    def _finalize_progress(inner_percent, message):
        fraction = 0.94 + (max(0.0, min(100.0, float(inner_percent))) / 100.0 * 0.06)
        JOB_REPORTER.progress(
            ((float(weight_done_before) + long_weight * fraction) / combined_weight) * 100.0,
            message=f"Finalizing long video: {message}",
            category="render",
        )

    with JOB_REPORTER.operation(
        "long-form finalize",
        timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
        message="Finalizing the long video.",
        category="render",
    ):
        # Same atomic hand-over as _render_clip: the dashboard must never
        # list a half-written long video as ready.
        partial_path = _partial_render_path(final_path)
        success = _finalize_clip_passthrough(joined_path, partial_path, _finalize_progress)
        if success:
            os.replace(partial_path, final_path)
        else:
            _remove_quietly(partial_path)
    if not success:
        raise RuntimeError("Long-form finalization failed.")

    JOB_REPORTER.artifact("long_1", final_path, message=f"Long video ready: {final_path}")
    for path in temp_segments + [manifest_path, joined_path]:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    return final_path


def _build_longform_metadata_entry(plan, output_filename):
    chapters = longform.build_chapters(plan.get("segments") or [])
    description = str(plan.get("youtube_description") or "")
    total_duration = round(float(plan.get("total_duration") or 0.0), 3)
    public_segment_keys = {
        "segment_id", "chapter_id", "chapter_title", "role", "start", "end",
        "unit_start_id", "unit_end_id", "priority", "reason", "cut_alignment",
        "replay_in_body", "boundary_confidence",
    }
    public_segments = [
        {key: value for key, value in segment.items() if key in public_segment_keys}
        for segment in (plan.get("segments") or [])
    ]
    return {
        "video_type": "long",
        "output_filename": os.path.basename(output_filename),
        "start": 0.0,
        "end": total_duration,
        "duration": total_duration,
        "title": str(plan.get("video_title") or "Long Video"),
        "youtube_description": description,
        "chapters": chapters,
        "segments": public_segments,
        "description_with_chapters": longform.build_youtube_description(description, chapters),
        "warnings": plan.get("warnings") or [],
        "aspect_ratio": "16:9",
        "planner_version": plan.get("planner_version"),
        "duration_reason": plan.get("duration_reason") or "",
        "editorial_review": plan.get("editorial_review") or {},
        "dropped_topics": plan.get("dropped_topics") or [],
        "cold_open_replayed": bool(plan.get("cold_open_replayed")),
        "local_scene_alignment": plan.get("local_scene_alignment") or {},
    }


def _longform_result_has_valid_plan(
    result,
    *,
    require_reviewed_v2=False,
    transcript_fingerprint=None,
):
    if not isinstance(result, dict):
        return False
    plan = result.get("plan_data")
    valid = bool(
        isinstance(plan, dict)
        and plan.get("viable") is True
        and isinstance(plan.get("segments"), list)
        and plan["segments"]
        and float(plan.get("total_duration") or 0) > 0
    )
    if not valid:
        return False
    if require_reviewed_v2:
        if int(plan.get("planner_version") or 0) != longform.PLANNER_VERSION:
            return False
        if int(plan.get("quality_gate_version") or 0) != longform.QUALITY_GATE_VERSION:
            return False
        review = plan.get("editorial_review")
        if not isinstance(review, dict) or review.get("approved") is not True:
            return False
        if transcript_fingerprint and plan.get("transcript_fingerprint") != transcript_fingerprint:
            return False
    return True


def _analyze_longform_with_fallback(
    transcript,
    duration,
    *,
    output_dir,
    video_title,
    resume_requested,
    resume_phase,
    windows=None,
    scored_windows=None,
):
    result_path = os.path.join(output_dir, f"{video_title}_longform_result.json")
    current_units = longform.build_editorial_units(
        transcript,
        duration,
        strong_pause_seconds=LONGFORM_STRONG_PAUSE_SECONDS,
        fallback_window_seconds=LONGFORM_PAUSE_FALLBACK_WINDOW_SECONDS,
        boundary_padding_seconds=LONGFORM_BOUNDARY_PADDING_SECONDS,
    )
    current_fingerprint = longform.transcript_fingerprint(current_units) if current_units else None
    if resume_requested and resume_phase != "analyze":
        checkpoint = _load_json_file(result_path)
        if _longform_result_has_valid_plan(
            checkpoint,
            require_reviewed_v2=True,
            transcript_fingerprint=current_fingerprint,
        ):
            JOB_REPORTER.artifact("longform_result", result_path)
            return checkpoint

    result = get_longform_plan(
        transcript,
        duration,
        output_dir=output_dir,
        video_title=video_title,
        windows=windows,
        scored_windows=scored_windows,
    )
    _save_json_file(result_path, result)
    JOB_REPORTER.artifact("longform_result", result_path)
    return result


def _render_full_video_fallback(
    *,
    transcript,
    duration,
    output_dir,
    video_title,
    input_video,
    output_format,
    layout_style,
    metadata_file,
    analysis_error,
    attempts,
    cost_analysis=None,
    video_type="shorts",
    long_video_skipped_reason=None,
):
    """Render the complete source when Shorts/Auto analysis yields no output."""
    print("❌ Failed to identify a viable edit. Converting the whole video as fallback.")
    JOB_REPORTER.set_phase(
        "render",
        "Rendering fallback video",
        message="AI analysis produced no viable edit; rendering the full source.",
    )
    JOB_REPORTER.set_output_seconds(duration)
    output_file = _full_render_filename(output_dir, video_title, output_format)
    with JOB_REPORTER.operation(
        "fallback render",
        timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
        message="Fallback renderer started.",
        category="render",
    ):
        success = _render_clip(
            input_video,
            output_file,
            output_format=output_format,
            layout_style=layout_style,
            progress_callback=lambda percent, message: JOB_REPORTER.progress(
                percent,
                message=message,
                category="render",
            ),
        )
    if not success:
        raise RuntimeError("Full-video fallback rendering failed.")

    metadata = _build_fallback_metadata(
        video_title=video_title,
        transcript=transcript,
        duration=duration,
        output_filename=output_file,
        analysis_error=analysis_error,
        attempts=attempts,
        cost_analysis=cost_analysis,
        video_type=video_type,
    )
    if long_video_skipped_reason:
        metadata["long_video_skipped_reason"] = long_video_skipped_reason
    _save_json_file(metadata_file, metadata)
    JOB_REPORTER.artifact(
        "metadata",
        metadata_file,
        message=f"Saved fallback metadata to {metadata_file}",
    )
    JOB_REPORTER.emit(
        "result_mode",
        message="Output mode: full_video_fallback",
        processing_mode="full_video_fallback",
        analysis_status=metadata["analysis_status"],
        analysis_error=metadata["analysis_error"],
    )
    JOB_REPORTER.warning("Fallback video rendered after AI analysis failed.")
    return metadata


def _run_video_type_pipeline(
    video_type,
    *,
    transcript,
    duration,
    analysis_result,
    output_dir,
    video_title,
    input_video,
    output_format,
    layout_style,
    resume_requested,
    resume_phase,
    metadata_file,
    analysis_result_file,
    source_url,
):
    del source_url  # Source provenance already lives in analysis_input.json.
    JOB_REPORTER.stats_excluded_phases = (
        set(getattr(JOB_REPORTER, "stats_excluded_phases", ()) or ()) | {"analyze", "render"}
    )
    _validate_longform_source_duration(video_type, duration)
    if video_type == "long":
        # Long-only runs never consume Shorts analysis. Discarding it also
        # prevents stale resume metadata/costs from contaminating this result.
        analysis_result = None

    shorts_data = None
    long_result = None
    long_plan = None
    long_skipped_reason = None

    if video_type == "auto":
        if not analysis_result or resume_phase == "analyze":
            JOB_REPORTER.set_phase("analyze", "Analyzing with Gemini", message="Finding Shorts and long-form material...")
            analysis_result = get_viral_clips(
                transcript,
                duration,
                output_dir=output_dir,
                video_title=video_title,
                defer_terminal_error=True,
            )
            _save_json_file(analysis_result_file, analysis_result)
            JOB_REPORTER.artifact("analysis_result", analysis_result_file)
        if isinstance(analysis_result.get("clips_data"), dict):
            shorts = analysis_result["clips_data"].get("shorts")
            if isinstance(shorts, list) and shorts:
                shorts_data = dict(analysis_result["clips_data"])
                shorts_data["shorts"] = [dict(item) for item in shorts]

        if duration >= LONGFORM_MIN_SOURCE_SECONDS:
            long_result = _analyze_longform_with_fallback(
                transcript,
                duration,
                output_dir=output_dir,
                video_title=video_title,
                resume_requested=resume_requested,
                resume_phase=resume_phase,
                windows=analysis_result.get("windows"),
                scored_windows=analysis_result.get("scored_windows"),
            )
            if _longform_result_has_valid_plan(long_result):
                long_plan = long_result["plan_data"]
        else:
            long_skipped_reason = (
                f"source_too_short ({int(duration)}s < {int(LONGFORM_MIN_SOURCE_SECONDS)}s)"
            )
    else:
        JOB_REPORTER.set_phase("analyze", "Planning long video", message="Building a coherent long-form edit...")
        long_result = _analyze_longform_with_fallback(
            transcript,
            duration,
            output_dir=output_dir,
            video_title=video_title,
            resume_requested=resume_requested,
            resume_phase=resume_phase,
        )
        if _longform_result_has_valid_plan(long_result):
            long_plan = long_result["plan_data"]

    if long_plan and int(long_plan.get("planner_version") or 0) == longform.PLANNER_VERSION:
        long_plan = _refine_longform_cut_plan(long_plan, input_video)
        if isinstance(long_result, dict):
            long_result["plan_data"] = long_plan
            _save_json_file(
                os.path.join(output_dir, f"{video_title}_longform_result.json"),
                long_result,
            )

    has_shorts = bool(shorts_data and shorts_data.get("shorts"))
    has_long = bool(long_plan)
    short_error = analysis_result.get("error") if isinstance(analysis_result, dict) else None
    long_error = long_result.get("error") if isinstance(long_result, dict) else None
    analysis_attempts = (
        (analysis_result.get("attempts", []) if isinstance(analysis_result, dict) else [])
        + (long_result.get("attempts", []) if isinstance(long_result, dict) else [])
    )
    cost_analysis = _merge_cost_analyses([
        analysis_result.get("cost_analysis") if isinstance(analysis_result, dict) else None,
        long_result.get("cost_analysis") if isinstance(long_result, dict) else None,
    ])
    if not has_shorts and not has_long:
        details = "; ".join(part for part in (short_error, long_error, long_skipped_reason) if part)
        auto_fallback_allowed = (
            duration > 0
            and AUTO_FULL_VIDEO_FALLBACK_MAX_SECONDS > 0
            and duration <= AUTO_FULL_VIDEO_FALLBACK_MAX_SECONDS
        )
        if video_type == "auto" and auto_fallback_allowed:
            return _render_full_video_fallback(
                transcript=transcript,
                duration=duration,
                output_dir=output_dir,
                video_title=video_title,
                input_video=input_video,
                output_format=output_format,
                layout_style=layout_style,
                metadata_file=metadata_file,
                analysis_error=details or "No viable Auto output was produced.",
                attempts=analysis_attempts,
                cost_analysis=cost_analysis,
                video_type=video_type,
                long_video_skipped_reason=long_skipped_reason,
            )
        if video_type == "auto":
            if duration <= 0:
                fallback_limit = "full-video fallback disabled because source duration is unknown"
            elif AUTO_FULL_VIDEO_FALLBACK_MAX_SECONDS <= 0:
                fallback_limit = "full-video fallback disabled by configuration"
            else:
                fallback_limit = (
                    "full-video fallback disabled because source duration "
                    f"{int(duration)}s exceeds the configured "
                    f"{int(AUTO_FULL_VIDEO_FALLBACK_MAX_SECONDS)}s limit"
                )
            details = "; ".join(part for part in (details, fallback_limit) if part)
        raise RuntimeError(
            "No viable Shorts or bounded long-form video could be produced"
            + (f": {details}" if details else ".")
        )

    if has_shorts:
        for index, clip in enumerate(shorts_data["shorts"]):
            clip["output_filename"] = f"{video_title}_clip_{index + 1}.mp4"
    long_filename = f"{video_title}_long_1.mp4"
    long_entries = [_build_longform_metadata_entry(long_plan, long_filename)] if has_long else []
    if has_shorts and has_long:
        processing_mode = "clips_and_long"
    elif has_long:
        processing_mode = "long_video"
    else:
        processing_mode = "clips"

    analysis_errors = [item for item in (short_error, long_error) if item]
    metadata = {
        "schema_version": 1,
        "processing_mode": processing_mode,
        "video_type": video_type,
        "analysis_status": "success" if not analysis_errors else "partial",
        "analysis_error": "; ".join(analysis_errors) or None,
        "analysis_attempts": analysis_attempts,
        "analysis_coverage": (
            analysis_result.get("analysis_coverage") if isinstance(analysis_result, dict)
            else long_result.get("analysis_coverage") if isinstance(long_result, dict) else None
        ),
        "longform_analysis_coverage": long_result.get("analysis_coverage") if isinstance(long_result, dict) else None,
        "cost_analysis": cost_analysis,
        "transcript": transcript,
        "shorts": shorts_data.get("shorts", []) if has_shorts else [],
        "long_videos": long_entries,
    }
    if long_skipped_reason:
        metadata["long_video_skipped_reason"] = long_skipped_reason
    _save_json_file(metadata_file, metadata)
    JOB_REPORTER.artifact("metadata", metadata_file)
    JOB_REPORTER.emit(
        "result_mode",
        message=f"Output mode: {processing_mode}",
        processing_mode=processing_mode,
        analysis_status=metadata["analysis_status"],
        analysis_error=metadata["analysis_error"],
    )

    shorts_weight = sum(
        max(0.001, float(item["end"]) - float(item["start"]))
        for item in metadata["shorts"]
    )
    long_weight = float(long_plan.get("total_duration") or 0.0) if has_long else 0.0
    total_weight = max(0.001, shorts_weight + long_weight)
    JOB_REPORTER.set_output_seconds(total_weight)
    JOB_REPORTER.set_phase(
        "render",
        "Rendering selected videos",
        message="Rendering Shorts first, then the long video..." if has_shorts and has_long else "Rendering selected video output...",
    )
    render_errors = []
    shorts_rendered = False
    long_rendered = False
    completed_shorts = []
    rendered_shorts_weight = 0.0
    if has_shorts:
        try:
            _render_shorts_clips(
                shorts_data,
                input_video,
                output_dir,
                output_format,
                layout_style,
                video_title=video_title,
                weight_done_before=0.0,
                total_weight=total_weight,
                completed_callback=lambda _index, clip: completed_shorts.append(dict(clip)),
            )
            shorts_rendered = True
            rendered_shorts_weight = shorts_weight
        except Exception as exc:
            if not has_long:
                raise
            _cleanup_render_temp_files([
                os.path.join(output_dir, f"{prefix}{os.path.basename(str(item.get('output_filename') or ''))}")
                for item in shorts_data["shorts"]
                if item.get("output_filename")
                for prefix in ("temp_", "temp_partial_")
            ])
            if completed_shorts:
                metadata["shorts"] = completed_shorts
                shorts_rendered = True
                rendered_shorts_weight = sum(
                    max(0.001, float(item["end"]) - float(item["start"]))
                    for item in completed_shorts
                )
                message = (
                    f"Shorts render stopped after {len(completed_shorts)} completed clip(s); "
                    f"keeping them and continuing with the long video: {exc}"
                )
            else:
                message = f"Shorts render failed; continuing with the long video: {exc}"
            render_errors.append(message)
            JOB_REPORTER.warning(message, category="render", recoverable=True)
    if has_long:
        try:
            long_weight_done_before = rendered_shorts_weight
            long_render_total = max(0.001, rendered_shorts_weight + long_weight)
            if render_errors:
                JOB_REPORTER.set_phase(
                    "render",
                    "Rendering long video",
                    message="Shorts render stopped; rendering the long video independently...",
                )
                JOB_REPORTER.set_output_seconds(long_render_total)
            _render_longform_video(
                long_plan,
                input_video,
                output_dir,
                video_title,
                weight_done_before=long_weight_done_before,
                total_weight=long_render_total,
            )
            long_rendered = True
        except Exception as exc:
            if not has_shorts:
                raise
            _cleanup_render_temp_files(
                [
                    os.path.join(
                        output_dir,
                        f"temp_{video_title}_long_seg_{index:03d}.mp4",
                    )
                    for index in range(1, len(long_plan.get("segments") or []) + 1)
                ]
                + [
                    os.path.join(output_dir, f"temp_{video_title}_long_concat.txt"),
                    os.path.join(output_dir, f"temp_{video_title}_long_joined.mp4"),
                ]
            )
            if shorts_rendered:
                message = f"Long-video render failed; keeping the rendered Shorts: {exc}"
            else:
                message = f"Long-video render also failed: {exc}"
            render_errors.append(message)
            JOB_REPORTER.warning(message, category="render", recoverable=True)

    if not shorts_rendered and not long_rendered:
        raise RuntimeError("All planned Auto outputs failed to render: " + "; ".join(render_errors))

    if render_errors:
        metadata["shorts"] = metadata["shorts"] if shorts_rendered else []
        metadata["long_videos"] = metadata["long_videos"] if long_rendered else []
        if shorts_rendered and long_rendered:
            processing_mode = "clips_and_long"
        elif long_rendered:
            processing_mode = "long_video"
        else:
            processing_mode = "clips"
        metadata["processing_mode"] = processing_mode
        metadata["analysis_status"] = "partial"
        metadata["render_errors"] = render_errors
        metadata["analysis_error"] = "; ".join(analysis_errors + render_errors)
        _save_json_file(metadata_file, metadata)
        JOB_REPORTER.artifact("metadata", metadata_file)
        JOB_REPORTER.emit(
            "result_mode",
            message=f"Output mode after partial render: {processing_mode}",
            processing_mode=processing_mode,
            analysis_status=metadata["analysis_status"],
            analysis_error=metadata["analysis_error"],
        )
        actual_output_weight = (
            rendered_shorts_weight
            + (long_weight if long_rendered else 0.0)
        )
        JOB_REPORTER.set_output_seconds(actual_output_weight)
    return metadata


def _ensure_dir(path: str) -> str:
    if path:
        os.makedirs(path, exist_ok=True)
    return path


def _ffprobe_video_duration(video_path):
    """Return a positive media duration, or 0 when ffprobe cannot provide one."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                video_path,
            ],
            capture_output=True,
            timeout=60,
        )
        if result.returncode != 0:
            return 0.0
        duration = float((result.stdout or b"").strip() or 0)
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, OverflowError):
        return 0.0
    return duration if math.isfinite(duration) and duration > 0 else 0.0


def _get_video_duration(video_path):
    cap = None
    try:
        cap = cv2.VideoCapture(video_path)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        frame_count = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = frame_count / fps if fps > 0 and frame_count > 0 else 0.0
        if math.isfinite(duration) and duration > 0:
            return duration
    except Exception:
        pass
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
    return _ffprobe_video_duration(video_path)


def _find_source_video(resume_dir: str, *, require_audio: bool = False):
    """Locate the downloaded/uploaded source video in a job directory."""
    skip_prefixes = ("temp_", "subtitled_", "hook_", "hooked_", "edited_", "translated_")
    candidates = []
    for path in sorted(glob.glob(os.path.join(resume_dir, "*.mp4"))):
        name = os.path.basename(path)
        if name.startswith(skip_prefixes):
            continue
        if re.search(r"_(?:clip|long)_\d+\.mp4$", name) or name.endswith((
            "_vertical.mp4", "_square.mp4", "_original.mp4",
        )):
            continue
        # yt-dlp leaves per-format files (Title.f625.mp4) behind when it is
        # killed before the merge. The video-only one is the largest file in the
        # directory, so picking by size would resume on a silent video.
        if re.search(r"\.f\d+\.mp4$", name):
            continue
        # FFmpegMergerPP writes to <title>.temp.mp4 and only renames it after a
        # successful mux. Its presence therefore proves the merge was interrupted.
        if name.lower().endswith(".temp.mp4"):
            continue
        streams = _probe_stream_types(path)
        if streams is not None and "video" not in streams:
            continue
        # None means ffprobe could not run, not that audio is missing. The
        # name filters above already excluded the video-only .fNNN fragments,
        # so an unprobeable remaining candidate is kept rather than forcing a
        # needless re-download (see _probe_stream_types).
        if require_audio and streams is not None and "audio" not in streams:
            continue
        candidates.append(path)
    # If several remain, the source is by far the largest one.
    return max(candidates, key=os.path.getsize) if candidates else None


def _probe_stream_types(path: str):
    """Stream types ffprobe finds in a file.

    Returns None when ffprobe itself could not run — the caller must not treat
    that as "file is broken", or a missing ffprobe would delete healthy videos.
    An empty set means ffprobe ran and rejected the file.
    """
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", path],
            capture_output=True, timeout=60,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return set()
    return {
        line.strip()
        for line in (result.stdout or b"").decode("utf-8", "ignore").splitlines()
        if line.strip()
    }


def _reusable_merged_download(path: str) -> bool:
    """Whether an existing final mp4 can serve a resumed download.

    The final <title>.mp4 only ever appears through a completed single-file
    download or a completed merge (FFmpegMergerPP renames its .temp.mp4 only
    on success), so on an unknown probe result the file is kept: deleting a
    healthy multi-gigabyte download over a probe hiccup is the worse failure
    (see _probe_stream_types). Only a probe that PROVES missing streams
    rejects the file.
    """
    streams = _probe_stream_types(path)
    return streams is None or {"video", "audio"}.issubset(streams)


def _clean_partial_download(resume_dir: str):
    """Drop half-merged mp4 files before a resume re-runs the download.

    yt-dlp's merge writes the final Title.mp4 in place; a job killed mid-merge
    leaves a truncated file that would either fail later or silently lose its
    audio track. The per-format files and .part fragments are kept on purpose so
    the resumed download only redoes the merge.
    """
    removed = []
    for path in sorted(glob.glob(os.path.join(resume_dir, "*.mp4"))):
        name = os.path.basename(path)
        if re.search(r"\.f\d+\.mp4$", name) or re.search(r"_(?:clip|long)_\d+\.mp4$", name):
            continue
        if name.endswith(("_vertical.mp4", "_square.mp4", "_original.mp4")):
            continue
        if name.lower().endswith(".temp.mp4"):
            try:
                os.remove(path)
                removed.append(name)
            except OSError:
                pass
            continue
        streams = _probe_stream_types(path)
        if streams is None:
            print(f"⚠️ Could not probe {name} — keeping it to be safe.")
            continue
        if "video" in streams and "audio" in streams:
            continue
        try:
            os.remove(path)
            removed.append(name)
        except OSError:
            pass
    if removed:
        print(f"🧹 Removed incomplete download artifacts: {', '.join(removed)}")
    return removed


def _load_render_config(output_dir: str) -> dict:
    """Per-job render settings (e.g. output format), persisted so resumes keep
    rendering the same way the job was started."""
    path = os.path.join(output_dir, "render_config.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _load_resume_context(resume_dir: str, fallback_input: Optional[str] = None):
    analysis_input_files = sorted(glob.glob(os.path.join(resume_dir, "*_analysis_input.json")))
    if not analysis_input_files:
        # The job died before the transcript/analysis checkpoints were written
        # (e.g. frozen mid-transcription). If the source video survived,
        # resume from the transcription phase instead of failing — the
        # pipeline handles transcript=None by transcribing again.
        source_url = None
        state_file = os.path.join(resume_dir, "job_state.json")
        if os.path.exists(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    source_url = json.load(f).get("source_url")
            except Exception:
                pass
        source_video = _find_source_video(resume_dir, require_audio=bool(source_url))
        if not source_video and fallback_input and os.path.exists(fallback_input):
            # Local uploads live outside the job directory (uploads/), so
            # nothing can be found in resume_dir. The server passes the
            # persisted upload path back in for exactly this case. ffprobe
            # returning None means it could not run — keep the file then, the
            # policy _probe_stream_types documents.
            streams = _probe_stream_types(fallback_input)
            if streams is None or "video" in streams:
                source_video = fallback_input

        if not source_video:
            # Job died mid-download (only a .part file left, or nothing at
            # all). With a known source URL the pipeline can re-download
            # instead of failing — yt-dlp even continues partial .part files.
            if not source_url:
                raise FileNotFoundError(f"No analysis input file found in {resume_dir}")
            print("🔁 No checkpoints or source video found — re-downloading source for resume.")
            return {
                "output_dir": resume_dir,
                "video_title": None,
                "input_video": None,
                "source_url": source_url,
                "duration": 0.0,
                "transcript": None,
                "analysis_result": None,
                "metadata": None,
            }

        video_title = os.path.splitext(os.path.basename(source_video))[0]

        print(f"🔁 No checkpoints found — resuming from source video: {os.path.basename(source_video)}")
        return {
            "output_dir": resume_dir,
            "video_title": video_title,
            "analysis_input_file": os.path.join(resume_dir, f"{video_title}_analysis_input.json"),
            "analysis_result_file": os.path.join(resume_dir, f"{video_title}_analysis_result.json"),
            "metadata_file": os.path.join(resume_dir, f"{video_title}_metadata.json"),
            "transcript_file": os.path.join(resume_dir, f"{video_title}_transcript.json"),
            "words_file": os.path.join(resume_dir, f"{video_title}_words.json"),
            "input_video": source_video,
            "source_url": source_url,
            "duration": 0.0,
            "transcript": None,
            "analysis_result": None,
            "metadata": None,
        }

    analysis_input_file = analysis_input_files[0]
    video_title = os.path.basename(analysis_input_file).replace("_analysis_input.json", "")
    with open(analysis_input_file, "r", encoding="utf-8") as f:
        analysis_input_payload = json.load(f)

    analysis_result_file = os.path.join(resume_dir, f"{video_title}_analysis_result.json")
    metadata_file = os.path.join(resume_dir, f"{video_title}_metadata.json")
    transcript_file = os.path.join(resume_dir, f"{video_title}_transcript.json")
    words_file = os.path.join(resume_dir, f"{video_title}_words.json")

    transcript = analysis_input_payload.get("transcript")
    if not transcript and os.path.exists(transcript_file):
        with open(transcript_file, "r", encoding="utf-8") as f:
            transcript = json.load(f)

    analysis_result = None
    if os.path.exists(analysis_result_file):
        with open(analysis_result_file, "r", encoding="utf-8") as f:
            analysis_result = json.load(f)

    metadata = None
    if os.path.exists(metadata_file):
        with open(metadata_file, "r", encoding="utf-8") as f:
            metadata = json.load(f)

    input_video = analysis_input_payload.get("input_video")
    source_url = analysis_input_payload.get("source_url")
    if source_url and input_video and os.path.exists(input_video):
        # The checkpoint recorded this path after a successful download, so
        # the probe is only a sanity re-check. Discard the file solely when
        # ffprobe PROVES streams are missing — None means the probe could not
        # run, and clearing on that would force a needless re-download of a
        # healthy file (see _probe_stream_types).
        streams = _probe_stream_types(input_video)
        if streams is not None and not {"video", "audio"}.issubset(streams):
            input_video = None

    return {
        "output_dir": resume_dir,
        "video_title": video_title,
        "analysis_input_file": analysis_input_file,
        "analysis_result_file": analysis_result_file,
        "metadata_file": metadata_file,
        "transcript_file": transcript_file,
        "words_file": words_file,
        "input_video": input_video,
        "source_url": source_url,
        "duration": float(analysis_input_payload.get("video_duration") or 0.0),
        "transcript": transcript,
        "analysis_result": analysis_result,
        "metadata": metadata,
    }


def _analysis_result_has_valid_clips(analysis_result) -> bool:
    if not isinstance(analysis_result, dict):
        return False
    clips_data = analysis_result.get("clips_data")
    if not isinstance(clips_data, dict):
        return False
    shorts = clips_data.get("shorts")
    return isinstance(shorts, list) and len(shorts) > 0


def _analysis_result_has_reusable_scores(analysis_result) -> bool:
    return bool(
        isinstance(analysis_result, dict)
        and isinstance(analysis_result.get("windows"), list)
        and analysis_result.get("windows")
        and isinstance(analysis_result.get("scored_windows"), list)
        and analysis_result.get("scored_windows")
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="AutoCrop-Vertical with Viral Clip Detection.")
    input_group = parser.add_mutually_exclusive_group(required=False)
    input_group.add_argument('-i', '--input', type=str, help="Path to the input video file.")
    input_group.add_argument('-u', '--url', type=str, help="YouTube URL to download and process.")
    parser.add_argument('-o', '--output', type=str, help="Output directory or file (if processing whole video).")
    parser.add_argument('--keep-original', action='store_true',
                        help="No effect, kept for old scripts: the downloaded source is always kept for resume.")
    parser.add_argument('--skip-analysis', action='store_true', help="Skip AI analysis and convert the whole video (takes precedence over --video-type).")
    parser.add_argument('--resume-dir', type=str, help="Resume a previous job from its output directory.")
    parser.add_argument('--resume-phase', choices=['transcribe', 'analyze', 'render'], help="Force resume from a specific phase.")
    parser.add_argument('--format', dest='output_format', choices=list(OUTPUT_FORMAT_CHOICES), default='vertical',
                        help="Output format: vertical (9:16), original (source geometry), square (1:1). Legacy auto/horizontal values remain accepted.")
    parser.add_argument('--layout', dest='layout_style', choices=list(LAYOUT_STYLES), default='smart',
                        help="Reframing layout: smart (split two-person shots), zoom (speaker zoom only), wide (always blurred wide).")
    parser.add_argument('--video-type', dest='video_type', choices=['shorts', 'long', 'auto'], default='shorts',
                        help="Output type: legacy Shorts, one coherent 16:9 long video, or Smart/Auto mixed output.")
    parser.add_argument('--job-id', type=str, help="Optional job id for structured worker events.")
    args = parser.parse_args()

    if not args.resume_dir and not args.input and not args.url:
        parser.error("You must provide --input, --url, or --resume-dir.")

    script_start_time = time.time()
    reporter = JobReporter(job_id=args.job_id)
    set_job_reporter(reporter)
    # The total ETA already counts transcription while the source downloads,
    # so it needs the GPU or CPU history from the start.
    reporter.phase_cost_variant["transcribe"] = whisper_runtime.resolve_whisper_config()["device"]
    _start_keepalive()
    _prevent_windows_sleep()

    try:
        transcript = None
        analysis_result = None
        clips_data = None
        duration = 0.0
        source_url = args.url

        if args.resume_dir:
            output_dir = _ensure_dir(args.resume_dir)
            resume_context = _load_resume_context(output_dir, fallback_input=args.input)
            _render_config = _load_render_config(output_dir)
            output_format = normalize_output_format(
                _render_config.get("output_format") or args.output_format
            )
            layout_style = _render_config.get("layout_style") or args.layout_style
            video_type = _render_config.get("video_type") or args.video_type
            if video_type not in ("shorts", "long", "auto"):
                video_type = "shorts"
            if layout_style not in LAYOUT_STYLES:
                layout_style = "smart"
            input_video = resume_context["input_video"]
            video_title = resume_context["video_title"]
            source_url = resume_context["source_url"]
            duration = resume_context["duration"]
            transcript = resume_context["transcript"]
            analysis_result = resume_context["analysis_result"]
            force_analyze = args.resume_phase == "analyze"
            reusable_analysis = (
                _analysis_result_has_valid_clips(analysis_result)
                if video_type == "shorts"
                else (
                    _analysis_result_has_valid_clips(analysis_result)
                    or _analysis_result_has_reusable_scores(analysis_result)
                )
                if video_type == "auto"
                else False
            )
            if force_analyze or not reusable_analysis:
                analysis_result = None
            if (not input_video or not os.path.exists(input_video)) and source_url:
                # Source video lost (e.g. killed mid-download): re-download
                # instead of failing the resume. yt-dlp resumes .part files.
                reporter.set_phase("download", "Downloading source video",
                                   message="Source video missing — re-downloading for resume...")
                _clean_partial_download(output_dir)
                input_video, video_title = download_youtube_video(source_url, output_dir, resume=True)
            reporter.emit("resume", "Resuming previous job from saved checkpoints.", important=True, resumable=True)
        else:
            output_format = normalize_output_format(args.output_format)
            layout_style = args.layout_style
            video_type = args.video_type
            if args.url:
                if args.output and not args.skip_analysis:
                    output_dir = _ensure_dir(args.output)
                else:
                    if args.output and os.path.isdir(args.output):
                        output_dir = args.output
                    elif args.output and not os.path.isdir(args.output):
                        output_dir = os.path.dirname(args.output) or "."
                    else:
                        output_dir = "."
                # Persist the render settings before the download so a crash-resume keeps them.
                _save_json_file(os.path.join(output_dir, "render_config.json"),
                                {"output_format": output_format, "layout_style": layout_style, "video_type": video_type})
                reporter.set_phase("download", "Downloading source video", message="Starting YouTube download...")
                input_video, video_title = download_youtube_video(args.url, output_dir)
            else:
                input_video = args.input
                video_title = os.path.splitext(os.path.basename(input_video))[0]
                if args.output and not args.skip_analysis:
                    output_dir = _ensure_dir(args.output)
                else:
                    if args.output and os.path.isdir(args.output):
                        output_dir = args.output
                    elif args.output and not os.path.isdir(args.output):
                        output_dir = os.path.dirname(args.output) or os.path.dirname(input_video)
                    else:
                        output_dir = os.path.dirname(input_video)

        if not input_video or not os.path.exists(input_video):
            raise FileNotFoundError(f"Input file not found: {input_video}")

        # Persist render settings so a resume renders exactly like the original run.
        _save_json_file(os.path.join(output_dir, "render_config.json"),
                        {"output_format": output_format, "layout_style": layout_style, "video_type": video_type})
        print(f"🖼️  Output format: {output_format} | Layout: {layout_style} | Video type: {video_type}")

        reporter.artifact("source_video", input_video, message=f"Source video ready: {input_video}")
        duration = duration or _get_video_duration(input_video)
        reporter.emit("heartbeat", message="Source video loaded.", video_duration_seconds=round(float(duration), 3), important=False)

        # Explicit Long mode can never produce a valid result below the hard
        # source minimum. Reject it immediately after probing so Whisper is
        # not run for a job that is guaranteed to fail. --skip-analysis keeps
        # its documented precedence and still renders the complete source.
        if not args.skip_analysis:
            _validate_longform_source_duration(video_type, duration)

        transcript_file = os.path.join(output_dir, f"{video_title}_transcript.json")
        words_file = os.path.join(output_dir, f"{video_title}_words.json")
        analysis_input_file = os.path.join(output_dir, f"{video_title}_analysis_input.json")
        analysis_result_file = os.path.join(output_dir, f"{video_title}_analysis_result.json")
        metadata_file = os.path.join(output_dir, f"{video_title}_metadata.json")

        if args.skip_analysis and not args.resume_dir:
            reporter.set_phase("render", "Rendering full video", message="Skipping AI analysis and rendering the full video.")
            reporter.set_output_seconds(duration)
            output_file = args.output if args.output else _full_render_filename(
                output_dir, video_title, output_format,
            )
            with reporter.operation(
                "full-video render",
                timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
                message="Full-video renderer started.",
                category="render",
            ):
                success = _render_clip(
                    input_video,
                    output_file,
                    output_format=output_format,
                    layout_style=layout_style,
                    progress_callback=lambda percent, message: reporter.progress(percent, message=message, category="render"),
                )
            if not success:
                raise RuntimeError("Full-video render failed.")
        else:
            if not transcript or args.resume_phase == "transcribe":
                # Pick the ETA history of the device that will transcribe.
                whisper_cfg = whisper_runtime.resolve_whisper_config()
                reporter.phase_cost_variant["transcribe"] = whisper_cfg["device"]
                reporter.set_phase("transcribe", "Transcribing audio", message="Starting transcription...")
                gpu_model_ready = True
                if whisper_cfg["device"] == "cuda":
                    gpu_model_ready = _prefetch_whisper_model(reporter, whisper_cfg["model_size"])
                with reporter.operation(
                    "transcription",
                    timeout_seconds=max(BLOCKING_OPERATION_STALL_SECONDS, int(duration * 2.0)),
                    message="Transcription worker started.",
                    category="transcribe",
                ):
                    transcript = transcribe_video(input_video, duration, allow_gpu_download=gpu_model_ready)
                _save_json_file(transcript_file, transcript)
                reporter.artifact("transcript", transcript_file)
                words_payload = {"words": _extract_words_for_analysis(transcript)}
                _save_json_file(words_file, words_payload)
                reporter.artifact("words", words_file)

            analysis_input_payload = _build_analysis_input_payload(
                transcript_result=transcript,
                video_duration=duration,
                source_url=source_url,
                input_video=input_video,
            )
            _save_json_file(analysis_input_file, analysis_input_payload)
            print(f"📝 Saved analysis input to {analysis_input_file}")
            reporter.artifact("analysis_input", analysis_input_file)

            if video_type != "shorts":
                _run_video_type_pipeline(
                    video_type,
                    transcript=transcript,
                    duration=duration,
                    analysis_result=analysis_result,
                    output_dir=output_dir,
                    video_title=video_title,
                    input_video=input_video,
                    output_format=output_format,
                    layout_style=layout_style,
                    resume_requested=bool(args.resume_dir),
                    resume_phase=args.resume_phase,
                    metadata_file=metadata_file,
                    analysis_result_file=analysis_result_file,
                    source_url=source_url,
                )
            else:
                if not analysis_result or args.resume_phase == "analyze":
                    reporter.set_phase("analyze", "Analyzing with Gemini", message="Starting Gemini analysis...")
                    with reporter.operation(
                        "Gemini analysis",
                        timeout_seconds=BLOCKING_OPERATION_STALL_SECONDS,
                        message="Gemini analysis worker started.",
                        category="analyze",
                    ):
                        # A failed analysis is followed by the full-video
                        # fallback below, so it must not mark the job failed
                        # (the dashboard would stop polling and hide the
                        # fallback result).
                        analysis_result = get_viral_clips(
                            transcript,
                            duration,
                            output_dir=output_dir,
                            video_title=video_title,
                            defer_terminal_error=True,
                        )
                    _save_json_file(analysis_result_file, analysis_result)
                    reporter.artifact("analysis_result", analysis_result_file)

                clips_data = analysis_result["clips_data"]

                reporter.set_phase("render", "Rendering clips", message="Starting vertical render...")
                if not clips_data or 'shorts' not in clips_data:
                    _render_full_video_fallback(
                        transcript=transcript,
                        duration=duration,
                        output_dir=output_dir,
                        video_title=video_title,
                        input_video=input_video,
                        output_format=output_format,
                        layout_style=layout_style,
                        metadata_file=metadata_file,
                        analysis_error=analysis_result["error"],
                        attempts=analysis_result["attempts"],
                        cost_analysis=analysis_result["cost_analysis"],
                        video_type="shorts",
                    )
                else:
                    print(f"🔥 Found {len(clips_data['shorts'])} viral clips!")
                    clips_data['schema_version'] = 1
                    clips_data['processing_mode'] = 'clips'
                    clips_data['analysis_status'] = 'success'
                    clips_data['analysis_attempts'] = analysis_result["attempts"]
                    clips_data['transcript'] = transcript
                    for i, clip in enumerate(clips_data['shorts']):
                        clip['output_filename'] = f"{video_title}_clip_{i+1}.mp4"
                    _save_json_file(metadata_file, clips_data)
                    reporter.artifact("metadata", metadata_file)

                    _render_shorts_clips(
                        clips_data,
                        input_video,
                        output_dir,
                        output_format,
                        layout_style,
                        video_title=video_title,
                    )

        reporter.set_phase("finalize", "Finalizing output", message="Wrapping up artifacts...")
        if args.url:
            # Expected behaviour, not a problem: as a warning it flagged every
            # successful URL job in the UI.
            print(f"🗂️  Keeping downloaded source for resume/retention: {input_video}")

        total_time = time.time() - script_start_time
        print(f"\n⏱️  Total execution time: {total_time:.2f}s")
        reporter.summary("completed", f"Job completed in {total_time:.2f}s.", resumable=False)
    except Exception as e:
        print(f"❌ Fatal pipeline error: {e}")
        reporter.error(str(e), resumable=True)
        raise
