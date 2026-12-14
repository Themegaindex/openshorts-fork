"""Queue worker for new Shorts from a completed job. Never downloads or transcribes."""
import asyncio
import os
from pathlib import Path
import sys

from short_selection import ShortSearch
from subtitles import remap_transcript_segments


def _on_edit(transcript, segments):
    """Keep the exact edit offsets, but split long takes back into small
    speech units so analysis windows don't span entire chapters.
    """
    mapped, _ = remap_transcript_segments(transcript, segments)
    units = []
    for take in mapped["segments"]:
        words = take["words"]
        first = 0
        for i, word in enumerate(words):
            if (i + 1 == len(words) or word["end"] - words[first]["start"] >= 8
                    or str(word["word"]).endswith((".", "!", "?"))):
                part = words[first:i + 1]
                units.append({"start": part[0]["start"], "end": word["end"], "words": part,
                              "text": " ".join(w["word"].strip() for w in part)})
                first = i + 1
    mapped["segments"] = units
    return mapped


def _caption(output, index, clip, transcript, options, layers):
    # Reuse the same rendering and hook-safe placement as the subtitle API.
    # This process owns only the batch directory, never the parent's store.
    import app

    request = app.SubtitleRequest(job_id=output.name, clip_index=index, **options)
    entry = {"clean_source": clip["output_filename"], "hook": None, "subtitle": None}
    entry = asyncio.run(app._render_subtitle_entry(request, str(output), entry, transcript, clip, "short"))
    layers["clips"][str(index)] = entry
    app._save_clip_layers(str(output), layers)
    clip["video_url"] = f"/videos/{output.name}/{entry['current_render']}"
    clip["layers"] = app._clip_layer_summary(entry)


def run_batch(pipeline, output):
    config = pipeline._load_json_file(output / "shorts_request.json")
    metadata_path = Path(config["metadata"])
    transcript = pipeline._load_json_file(metadata_path)["transcript"]
    duration = config["duration"]
    scores = None
    if config["source"] == "long":
        transcript = _on_edit(transcript, config["segments"])
    else:
        stem = metadata_path.name.removesuffix("_metadata.json")
        scores = pipeline._load_json_file(metadata_path.with_name(stem + "_longform_scores.json"))
    if not os.path.isfile(config["input"]) or not any(s.get("words") for s in transcript["segments"]):
        raise ValueError("Source video or word timings are missing.")
    search = ShortSearch(config["source"], config["segments"], duration, config["used"],
                         config["length"], config["count"])
    reporter = pipeline.JOB_REPORTER
    reporter.set_phase("analyze", "Finding new highlights", video_duration_seconds=duration)
    result = pipeline.get_viral_clips(transcript, duration, str(output), "highlights",
                                      search=search, cached_scores=scores, defer_terminal_error=True)
    data = result.get("clips_data")
    if not data or not data.get("shorts"):
        raise ValueError(result.get("error") or "No new highlights found.")
    for i, clip in enumerate(data["shorts"], start=1):
        clip["output_filename"] = f"highlights_clip_{i}.mp4"
    completed = []
    metadata = {**data, "transcript": transcript, "shorts": completed, "video_type": "shorts",
                "processing_mode": "shorts_from_long", "analysis_status": "success"}
    layers = {"version": 2, "clips": {}, "legacy_entries": {}}

    def publish(index, clip):
        if config["style"] is not None:
            with reporter.operation(f"Captions {index + 1}", timeout_seconds=pipeline.BLOCKING_OPERATION_STALL_SECONDS,
                                    message=f"Adding captions to Short {index + 1}", category="render"):
                _caption(output, index, clip, transcript, config["style"], layers)
        # Expose only complete, editable clips. A later failure must not
        # discard earlier finished renders or reserve the unrendered ones.
        completed.append(clip)
        pipeline._save_json_file(output / "highlights_metadata.json", metadata)

    reporter.set_phase("render", "Rendering Shorts")
    pipeline._render_shorts_clips(data, config["input"], str(output), "vertical", config["layout"],
                                  video_title="highlights", completed_callback=publish)
    reporter.set_phase("finalize", "Finishing Shorts")


if __name__ == "__main__":
    import main

    directory = Path(sys.argv[1]).resolve()
    main.set_job_reporter(main.JobReporter(job_id=directory.name))
    main._start_keepalive()
    main._prevent_windows_sleep()
    try:
        run_batch(main, directory)
    except Exception as exc:
        main.JOB_REPORTER.error(getattr(exc, "detail", None) or str(exc), resumable=False)
        raise
    main.JOB_REPORTER.summary("completed", "Shorts ready.")
