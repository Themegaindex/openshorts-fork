"""Timed Canvas captions. Only trusted, local drawing code runs in the browser.

Store the small word timeline alongside other subtitle layers. On each burn
(including re-edits), stream transparent PNGs into the same FFmpeg graph as
the clean video and optional hook. Never store frame sequences on disk.
"""
import asyncio
import base64
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from bisect import bisect_right
from dataclasses import asdict
from itertools import groupby
from pathlib import Path
from typing import Literal, get_args

import caption_placement as cp
from longform import OBVIOUS_TRAILING_CONNECTORS, SENTENCE_END_RE


Preset = Literal["neon_noir", "tape_cut", "lumiere", "orbit_chrome", "redline", "candy_pop"]
PRESETS = get_args(Preset)
FPS = 30
PAGE = Path(__file__).resolve().parent / "dashboard" / "src" / "captions" / "canvas.html"


class BrowserUnavailable(RuntimeError):
    """Studio needs a local browser. Other subtitle renderers remain available."""


_BIND_RIGHT = OBVIOUS_TRAILING_CONNECTORS | set("""
    der die das den dem des ein eine einer eines einem einen im ins am an auf aus bei für in mit
    nach von vom vor zu zur zum über als wie ob obwohl so dass mein meine dein deine sein seine
    meinen seinem meinem deinem ihre ihrer ihren unser unsere jeder jede jeden jedes
    the a an this these those my your their our to for with of in at on from into as when that
""".split())
_WEAK = _BIND_RIGHT | set("""
    ich du er sie es wir ihr mich mir dir dich uns euch sich ihnen man ist bin sind seid war
    waren bist habe hast hat haben hatte hatten werden wird wurde wurden worden wäre kann könnte
    muss soll darf hätte ja mal halt nur auch dann noch jetzt hier da doch sehr schon also was wo
    wer welche dieser diese sozusagen ganz nicht
    i you he she it we they his her me us them is are was were be been being have has had
    do did does can could would will should just also then so very now what how there
""".split())


def _key(word):
    return re.sub(r"[^\w]", "", word).casefold()


def _keyword(words):
    """Prefer descriptive words, names and numbers over connective words."""
    def weight(i):
        word = words[i]
        key = _key(word)
        if not key or key in _WEAK:
            return 0
        return min(len(key), 12) + 2 * (i > 0 and word[0].isupper()) + 4 * any(c.isdigit() for c in key)

    best = max(range(len(words)), key=lambda i: (weight(i), i))
    return best if weight(best) else -1


def _break_cost(word):
    if word.endswith((",", ";", ":")):
        return -1.5
    return 3 if _key(word) in _BIND_RIGHT else 0


def _line_break(words, keyword):
    """Keep the accent in the display line when the phrase permits it."""
    def cost(i):
        left, right = len(" ".join(words[:i])), len(" ".join(words[i:]))
        return (abs(left - right) * .22 + _break_cost(words[i - 1])
                + (2 if 0 <= keyword < i else 0))

    return min(range(1, len(words)), default=0, key=cost)


def _display_lines(words, calm):
    """Keep the heading neutral and the accent in the larger display line."""
    keyword = _keyword(words)
    split = _line_break(words, keyword)
    if 0 <= keyword < split:
        # Move the break, never the word. Keep the original grouping and
        # timings, and avoid shrinking a long phrase to fit the second line.
        limit = 17 if calm else 13
        if keyword > 0 and len(" ".join(words[keyword:])) <= limit + 1:
            return keyword, keyword
        lower = _keyword(words[split:])
        if lower >= 0:
            return split, split + lower
        if len(" ".join(words)) <= limit:
            return 0, keyword
        # No meaningful word below the break. Use the line's native styling
        # instead of singling out a filler like "wenn".
        keyword = -1
    return split, keyword


def _phrase_groups(words, calm):
    """Choose adjacent phrases together, so a greedy cut cannot orphan the tail.

    Each candidate covers at most nine words. The score balances reading time,
    line lengths and grammatical breaks without ever rescheduling speech.
    """
    count = len(words)
    scores = [0.0] * (count + 1)
    stops = [count] * count
    target, limit = (1.55, 17) if calm else (1.0, 13)
    for i in reversed(range(count)):
        best = math.inf
        for j in range(i + 1, min(i + 9, count) + 1):
            part = words[i:j]
            text = [w["word"] for w in part]
            duration = min(part[-1]["end"], part[-1]["start"] + 1.55) - part[0]["start"]
            if j > i + 1 and (len(" ".join(text)) > 2 * limit + 2 or duration > target * 2):
                break
            split = _line_break(text, _keyword(text))
            longest = max(len(" ".join(text[:split])), len(" ".join(text[split:])))
            cost = 2 + ((duration - target) / target) ** 2
            cost += max(0, longest - limit) ** 2 * .18
            cost += max(0, target * .55 - duration) * 9
            if j == i + 1:
                cost += 3
            if j < count:
                cost += _break_cost(text[-1])
                if _key(words[j]["word"]) in OBVIOUS_TRAILING_CONNECTORS:
                    cost -= .7
            if cost + scores[j] < best:
                best, stops[i] = cost + scores[j], j
        scores[i] = best
    i = 0
    while i < count:
        yield words[i:stops[i]]
        i = stops[i]


def _phrases(words, calm, cuts):
    start = 0
    for i, word in enumerate(words[:-1]):
        following = words[i + 1]["start"]
        if (SENTENCE_END_RE.search(word["word"]) or following - word["end"] > .45
                or bisect_right(cuts, word["start"]) != bisect_right(cuts, following)):
            yield from _phrase_groups(words[start:i+1], calm)
            start = i + 1
    yield from _phrase_groups(words[start:], calm)


def write_plan(words, output_path, *, duration, preset, placement=None, alignment="bottom",
               fontsize=24, highlight_color=None, show_orbit=True, show_heart=True,
               show_streaks=True, longform_mode=False, cuts=()):
    """Plan phrase timing against absolute clip seconds, never cumulative delays."""
    settings = {
        "preset": preset, "size": min(24, max(14, fontsize)), "color": highlight_color,
        "showOrbit": show_orbit, "showHeart": show_heart, "showStreaks": show_streaks,
        "longformMode": longform_mode,
    }
    band = 0.0
    if placement:
        settings["zone"] = asdict(placement.safe_zone)
        width, height = placement.frame_size
        band = min(436 / 1920, width * (1 - 2 * placement.safe_zone.side) * 436 / (776 * height))
        band *= settings["size"] / 24
    # Whisper can give several tokens the same onset. They cannot occupy
    # separate cues, even when one happens to end in punctuation.
    grouped = []
    for onset, group in groupby(words, key=lambda w: w["start"]):
        tokens = list(group)
        grouped.append({"start": onset, "end": tokens[-1]["end"],
                        "word": " ".join(w["word"] for w in tokens)})
    blocks = list(_phrases(grouped, longform_mode, cuts))
    cues = []
    for index, block in enumerate(blocks):
        start, last = block[0]["start"], block[-1]
        next_start = blocks[index + 1][0]["start"] if index + 1 < len(blocks) else duration
        cut = bisect_right(cuts, start)
        deadline = min(duration, next_start, cuts[cut] if cut < len(cuts) else duration)
        # Spend only available silence. Whisper may stretch an isolated word
        # across an entire pause. Never let it sit there for several seconds.
        hold = .38 if longform_mode else .20
        spoken_end = min(last["end"], last["start"] + 1.55)
        end = min(deadline, max(spoken_end + hold, start + (.85 if longform_mode else .52)))
        if end <= start:
            continue
        slot = placement.slot_for_block(start, end, band) if placement else alignment
        # A transcription token can itself contain spaces (e.g. "New York").
        # Keep every displayed word and give it the token's timestamp.
        timed_words = [(text, w["start"]) for w in block for text in w["word"].split()]
        tokens = [text for text, _ in timed_words]
        split, keyword = _display_lines(tokens, longform_mode)
        cues.append({
            "start": start, "end": end, "slot": slot,
            "lines": [" ".join(tokens[:split]), " ".join(tokens[split:])],
            "split": split, "starts": [timestamp for _, timestamp in timed_words],
            "highlight": keyword, "joined": end == next_start and index + 1 < len(blocks),
        })
    if not cues:
        return False
    with open(output_path, "w", encoding="utf-8") as file:
        json.dump({"settings": settings, "blocks": cues}, file, ensure_ascii=False, allow_nan=False)
    return True


async def _launch(playwright):
    from playwright.async_api import Error
    # Prefer the locally installed browser. No download during rendering.
    executable = shutil.which("chromium") or shutil.which("google-chrome")
    choices = [{"executable_path": executable}] if executable else []
    if sys.platform == "win32":
        choices.append({"channel": "msedge"})
    choices.extend([{}, {"channel": "chrome"}])
    for choice in choices:
        try:
            return await playwright.chromium.launch(headless=True, **choice)
        except Error as exc:
            last_error = exc
    raise BrowserUnavailable("Studio captions need Chromium, Chrome or Edge. "
                             "Run python -m playwright install chromium.") from last_error


def _frame_window(plan, size):
    """Crop the PNG stream to the union of occupied slots, aligned to 4:2:0."""
    w, h = size
    settings = plan["settings"]
    zone = settings.get("zone") or (
        {"top": .1, "bottom": .25, "side": .14} if w < h else
        {"top": .08, "bottom": .1, "side": .07}
    )
    top, bottom = h * zone["top"], h * (1 - zone["bottom"])
    scale = min(w * (1 - 2 * zone["side"]) / 776, h / (1920 if w < h else 1440),
                (bottom - top) / 436) * settings["size"] / 24
    half = 218 * scale
    centers = {"top": top + half, "bottom": bottom - half,
               "middle": max(top + half, min(h / 2, bottom - half))}
    used = [centers[block["slot"]] for block in plan["blocks"]]
    # Landscape designs can use up to 640 extra design pixels for long
    # words. Keep the stream window in step with renderer.js.
    ink_width = min(w * (1 - 2 * zone["side"]), (1416 if w >= h else 776) * scale)
    left = 2 * math.floor((w - ink_width) / 4)
    y = 2 * math.floor((min(used) - half) / 2)
    return left, y, w - 2 * left, math.ceil(max(used) + half) - y


def _schedule(blocks):
    """Reserve a frame for a short successor even across a sentence break."""
    ends = [math.ceil(block["end"] * FPS) for block in blocks]
    for i in range(len(ends) - 2, -1, -1):
        ends[i] = min(ends[i], ends[i + 1] - 1)
    previous = 0
    for block, end in zip(blocks, ends):
        end = max(end, previous + 1)
        first = max(previous, min(math.ceil(block["start"] * FPS), end - 1))
        yield block, first, end
        previous = end


def _frame_times(block, first, end):
    """Sample the final token even when it fits between two frame ticks."""
    for frame in range(first, min(first + 4, end)):
        time = max(frame / FPS, block["start"])
        if frame == end - 1:
            time = max(time, block["starts"][-1])
        yield time if time < block["end"] else block["starts"][-1]


async def _write_frames(stream, plan, size, window):
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BrowserUnavailable("Studio captions need Playwright. Update the backend requirements.") from exc

    async with async_playwright() as pw, await _launch(pw) as browser:
        page = await browser.new_page(offline=True)
        await page.goto(PAGE.as_uri())
        await page.evaluate("() => window.OpenShortsCaptions.ready()")
        await page.evaluate("""([frame, [left, top, width, height], settings]) => {
            const canvas = document.createElement('canvas');
            canvas.width = width;
            canvas.height = height;
            settings.viewport = {width:frame[0], height:frame[1], left, top};
            window.renderFrame = (block, time) => {
                window.OpenShortsCaptions.draw(canvas, block, time, settings);
                return canvas.toDataURL('image/png').split(',')[1];
            };
        }""", [size, window, plan["settings"]])
        blank = base64.b64decode(await page.evaluate("() => window.renderFrame(null, 0)"))
        frame = 0
        for block, first, end in _schedule(plan["blocks"]):
            while frame < first:
                stream.write(blank)
                await stream.drain()
                frame += 1
            # Send the words as data once per cue. Small batches bound memory
            # independent of transcript length and avoid a round trip per frame.
            await page.evaluate("block => { window.cue = block; }", block)
            while frame < end:
                times = list(_frame_times(block, frame, end))
                images = await page.evaluate("times => times.map(t => window.renderFrame(window.cue, t))", times)
                for image in images:
                    stream.write(base64.b64decode(image))
                await stream.drain()
                frame += len(times)
        stream.write(blank)
        await stream.drain()


def runner(path, size):
    """A fresh stream for every video_encoding attempt, including CPU fallback."""
    if not cp.valid_frame_size(size):
        raise ValueError("Cannot determine frame size for Studio captions")
    with open(path, encoding="utf-8") as file:
        plan = json.load(file)
    window = _frame_window(plan, size)

    async def encode(command, *, timeout, stdout, stderr, check):
        # Keep FFmpeg's diagnostics independent of the frame pipe. The same
        # deadline covers browser startup, drawing and the encoder.
        with tempfile.TemporaryFile() as log:
            process = await asyncio.create_subprocess_exec(
                *command, stdin=subprocess.PIPE, stdout=stdout, stderr=log,
            )
            try:
                async with asyncio.timeout(timeout):
                    try:
                        await _write_frames(process.stdin, plan, size, window)
                    except (BrokenPipeError, ConnectionResetError):
                        # The encoder may exit before reading the first PNG.
                        # Its return code decides whether to retry on CPU.
                        pass
                    process.stdin.close()
                    code = await process.wait()
                log.seek(0)
                result = subprocess.CompletedProcess(command, code, stderr=log.read())
                if check:
                    result.check_returncode()
                return result
            except TimeoutError as exc:
                raise subprocess.TimeoutExpired(command, timeout) from exc
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()

    def run(command, **kwargs):
        # Layer burns run in the API's synchronous rendering executor.
        return asyncio.run(encode(command, **kwargs))

    return run, window[:2]
