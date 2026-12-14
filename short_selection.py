"""Shorts from an existing edit. Times are seconds on the active media
timeline. Only source_ranges and the edit list use the original timeline.
"""
import math

from clip_selection import snap_clip_to_words

LENGTHS = {"auto": (15, 60), "15-30": (15, 30), "30-60": (30, 60)}


def edit_ranges(segments):
    result = []
    for segment in segments:
        start, end = float(segment["start"]), float(segment["end"])
        if not (0 <= start < end and math.isfinite(end)):
            raise ValueError("Invalid edit list")
        result.append((start, end))
    if not result:
        raise ValueError("Missing edit list")
    return result


def _overlap(a, b):
    return min(a[1], b[1]) - max(a[0], b[0]) > 1e-6


def _available(duration, blocked, minimum):
    cursor = 0.
    for start, end in sorted(blocked) + [(duration, duration)]:
        right = min(start, duration)
        if right - cursor >= minimum - 1e-7:
            yield round(cursor, 6), round(right, 6)
        cursor = max(cursor, end)


class ShortSearch:
    def __init__(self, source, segments, duration, used, length="auto", count=None):
        self.minimum, self.maximum = LENGTHS[length]
        self.count = count
        self.source = source
        edits = edit_ranges(segments) if source != "original" else []
        self.mapping = []
        blocked = [(a, b) for a, b in used]
        if source == "long":
            blocked = []
            offset = 0.
            for start, end in edits:
                self.mapping.append((offset, start, end))
                for left, right in used:
                    if _overlap((start, end), (left, right)):
                        blocked.append((offset + max(start, left) - start, offset + min(end, right) - start))
                offset += end - start
            duration = min(duration, offset)
        elif source == "unused":
            blocked.extend(edits)
        self.available = list(_available(duration, blocked, self.minimum))

    def source_ranges(self, start, end):
        if not self.mapping:
            return [(start, end)]
        ranges = []
        for offset, left, right in self.mapping:
            a = max(left, left + start - offset)
            b = min(right, left + end - offset)
            if b - a > 1e-6:
                ranges.append((round(a, 6), round(b, 6)))
        return ranges

    def details(self, ranked, windows, words, limit):
        """Intersect the ranked windows with free time *before* shortlisting.
        A high-scoring but already used scene must not displace a fresh one.
        """
        result = []
        seen = set()
        for item in ranked:
            w = windows[item["id"]]
            for left, right in self.available:
                if not _overlap((left, right), (w["start"], w["end"])):
                    continue
                start = max(left, w["start"] - 20)
                end = min(right, w["end"] + 20)
                if end - start < self.minimum - 1e-7 or (start, end) in seen:
                    continue
                seen.add((start, end))
                part = [word for word in words if start <= word["s"] and word["e"] <= end]
                if not part:
                    continue
                result.append({
                    "id": f"short_{len(result)+1:03d}", "start": start, "end": end,
                    "candidate_score": item.get("score", 0), "words": part,
                    "text": " ".join(word["w"].strip() for word in part),
                    "min_seconds": self.minimum, "max_seconds": self.maximum,
                })
                if len(result) >= limit:
                    return result
        return result

    def select(self, clips, windows, words, duration, limit):
        """Recheck the actual cuts after word snapping, including replays."""
        accepted, occupied = [], []
        by_id = {w["id"]: w for w in windows if w.get("id")}
        for clip in sorted(clips, key=lambda clip: -clip["predicted_score"]):
            start, end = clip["start"], clip["end"]
            supplied = clip.get("source_window_id")
            possible = [by_id[supplied]] if supplied in by_id else windows
            if not any(w["start"] <= start and end <= w["end"] for w in possible):
                continue
            # A silence pad may cross a blocked boundary. A valid cut that
            # already fills the free interval must survive that adjustment.
            bounds = next(((a, b) for a, b in self.available if a <= start and end <= b), None)
            if not bounds:
                continue
            snapped_start, snapped_end = snap_clip_to_words(
                start, end, words, duration, min_duration=self.minimum, max_duration=self.maximum,
            )
            if bounds[0] <= snapped_start and snapped_end <= bounds[1]:
                start, end = snapped_start, snapped_end
            if not self.minimum <= round(end - start, 3) <= self.maximum:
                continue
            if not any(start <= w["s"] < end for w in words):
                continue
            ranges = self.source_ranges(start, end)
            if not ranges or any(_overlap(a, b) for i, a in enumerate(ranges)
                                 for b in occupied + ranges[:i]):
                continue
            occupied.extend(ranges)
            accepted.append({**clip, "start": start, "end": end, "source_ranges": ranges})
            if len(accepted) >= min(self.count or limit, limit):
                break
        if not accepted:
            raise ValueError("No matching unused highlights. Try a different source or length.")
        return accepted
