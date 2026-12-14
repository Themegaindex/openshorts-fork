"""The offline Canvas renderer and the FFmpeg overlay share cue boundaries."""
import asyncio
import json
import shutil
import subprocess
import sys

import pytest

import studio_captions as studio
import subtitles


def _transcript():
    return {"segments": [{"words": [
        {"word": " Die", "start": 10.1, "end": 10.28},
        {"word": " Stadt", "start": 10.28, "end": 10.46},
        {"word": " leuchtet.", "start": 10.46, "end": 11.25},
        {"word": " Äpfel", "start": 11.28, "end": 11.52},
        {"word": " überall!", "start": 12.1, "end": 12.4},
    ]}]}


def test_studio_keeps_boundaries_pauses_and_single_words(tmp_path):
    path = tmp_path / "test.captions"
    assert subtitles.generate_studio(_transcript(), 10, 12.3, path, preset="orbit_chrome")
    blocks = json.loads(path.read_text(encoding="utf-8"))["blocks"]
    assert [b["lines"] for b in blocks] == [
        ["Die Stadt", "leuchtet."], ["", "Äpfel"], ["", "überall!"],
    ]
    assert blocks[0]["starts"] == pytest.approx([0.1, 0.28, 0.46])
    assert blocks[0]["split"] == 2
    assert blocks[-1]["end"] == pytest.approx(2.3)
    assert not subtitles.generate_studio(_transcript(), 30, 31, path, preset="candy_pop")


def test_studio_preserves_all_words_with_one_timestamp(tmp_path):
    path = tmp_path / "test.captions"
    clip = {"segments": [{"words": [{"word": " New York", "start": .32, "end": .33}]}]}
    assert subtitles.generate_studio(clip, 0, 1, path, preset="redline")
    block, = json.loads(path.read_text(encoding="utf-8"))["blocks"]
    assert block["lines"] == ["New", "York"]
    assert block["starts"] == [.32, .32]
    assert list(studio._frame_times(block, 9, 10)) == [.32]


def _plan(tmp_path, timed, *, duration, calm=True, cuts=()):
    transcript = {"segments": [{"words": [
        {"word": " " + word, "start": start, "end": end} for word, start, end in timed
    ]}]}
    path = tmp_path / "timing.captions"
    assert subtitles.generate_studio(transcript, 0, duration, path, preset="redline",
                                     longform_mode=calm, cuts=cuts)
    return json.loads(path.read_text(encoding="utf-8"))["blocks"]


def test_studio_groups_the_sentence_tail_and_accents_content(tmp_path):
    speech = [
        ("wenn", 0, .56), ("ich", .56, 1.64), ("eine", 1.64, 1.78),
        ("Bedrohung", 1.78, 2.14), ("sehe.", 2.14, 2.34),
        ("Dann", 3, 3.4), ("schütze", 3.4, 3.66), ("ich", 3.66, 3.78), ("mich.", 3.78, 3.9),
        ("Das", 4, 4.12), ("ist", 4.12, 4.23), ("normal.", 4.23, 4.45),
    ]
    blocks = _plan(tmp_path, speech, duration=5)
    assert [" ".join(c["lines"]) for c in blocks] == [
        "wenn ich eine Bedrohung sehe.", "Dann schütze ich mich.", "Das ist normal.",
    ]
    assert [c["highlight"] for c in blocks] == [3, 1, 2]
    assert [c["start"] for c in blocks] == [0, 3, 4]
    assert [s for c in blocks for s in c["starts"]] == [w[1] for w in speech]
    assert 2.34 < blocks[0]["end"] <= 3
    assert blocks[1]["end"] == 4 and blocks[1]["joined"]
    assert blocks[-1]["end"] == pytest.approx(4.85)  # .85s minimum, no extra hold to clip end


@pytest.mark.parametrize("preset", studio.PRESETS)
@pytest.mark.parametrize("calm", [False, True])
def test_studio_keeps_the_accent_on_the_display_line(tmp_path, preset, calm):
    phrases = ["du kommst zu mir.", "Weltmeister wird Tim.", "Kommst du?", "Gewonnen!"]
    words = [{"word": word, "start": i * 2 + j * .23, "end": i * 2 + (j + 1) * .23}
             for i, phrase in enumerate(phrases) for j, word in enumerate(phrase.split())]
    path = tmp_path / "test.captions"
    assert studio.write_plan(words, path, duration=8, preset=preset, longform_mode=calm, alignment="top")
    blocks = json.loads(path.read_text(encoding="utf-8"))["blocks"]
    assert [w for block in blocks for line in block["lines"] for w in line.split()] == [w["word"] for w in words]
    assert [t for block in blocks for t in block["starts"]] == [w["start"] for w in words]
    assert all(block["slot"] == "top" for block in blocks)
    assert all(b["split"] <= b["highlight"] < len(b["starts"]) for b in blocks)
    assert blocks[0]["lines"] == ["du", "kommst zu mir."]
    assert blocks[0]["highlight"] == 1
    assert blocks[-1]["lines"] == ["", "Gewonnen!"]


def test_accent_does_not_force_an_unreadable_line_or_a_filler(tmp_path):
    words = "Weltmeister und der Pokal.".split()
    cue, = _plan(tmp_path, [(w, i*.25, (i+1)*.25) for i, w in enumerate(words)], duration=2)
    assert cue["highlight"] == 3
    assert cue["lines"] == ["Weltmeister", "und der Pokal."]


def test_studio_calm_uses_gaps_but_never_delays_the_next_phrase(tmp_path):
    words = [("Los!", .1, .14), ("Ein", 1.2, 1.4), ("Satz", 1.4, 1.7),
             ("Neue", 1.7, 1.8), ("Szene.", 1.8, 2.0)]
    short = _plan(tmp_path, words, duration=2, cuts=[1.7], calm=False)
    long = _plan(tmp_path, words, duration=2, cuts=[1.7])
    assert .14 < short[0]["end"] < long[0]["end"] < 1.2
    for blocks in (short, long):
        assert [c["start"] for c in blocks] == [.1, 1.2, 1.7]
        assert [c["end"] for c in blocks[1:]] == [1.7, 2]


def test_studio_does_not_drop_same_onset_words_at_punctuation(tmp_path):
    cue, = _plan(tmp_path, [("Hallo.", .2, .2), ("Welt", .2, .5)], duration=1)
    assert cue["starts"] == [.2, .2]
    assert cue["lines"] == ["Hallo.", "Welt"]


@pytest.mark.parametrize("first_word", [" Neu", "Neu"])
def test_studio_keeps_the_first_word_after_a_fractional_cut(tmp_path, first_word):
    clip = {"segments": [{"words": [
        {"word": " Alt", "start": .1, "end": .7},
        {"word": first_word, "start": 10, "end": 10.4},
    ]}]}
    mapped, duration = subtitles.remap_transcript_segments(
        clip, [{"start": 0, "end": .7}, {"start": 10, "end": 11}])
    path = tmp_path / "edit.captions"
    assert subtitles.generate_studio(mapped, 0, duration, path, preset="redline", cuts=[.7, duration])
    before, after = json.loads(path.read_text(encoding="utf-8"))["blocks"]
    assert before["end"] == after["start"] == .7
    assert after["lines"] == ["", "Neu"]
    assert after["end"] >= 1.1


def test_studio_avoids_stale_words_and_one_frame_outros(tmp_path):
    words = [("Gericht", 0, 3.26), ("Ein", 4, 4.2), ("Thema.", 4.2, 4.24), ("Nein.", 5, 5.2)]
    blocks = _plan(tmp_path, words, duration=6)
    assert blocks[0]["end"] < 2
    assert blocks[1]["lines"] == ["Ein", "Thema."]
    assert 4.7 < blocks[1]["end"] <= blocks[2]["start"] == 5
    assert len(_plan(tmp_path, [("und", 0, .1), ("wenn", .1, .2)], duration=1)) == 1
    assert studio._keyword(["und", "wenn"]) == -1


def test_studio_final_frame_includes_a_subframe_token_without_showing_it_early():
    block = {"start": 0, "starts": [0, .32], "end": .33}
    times = [t for first in (0, 4, 8) for t in studio._frame_times(block, first, 10)]
    assert times[:-1] == pytest.approx([n / 30 for n in range(9)])
    assert times[-1] == .32


def test_studio_schedules_short_adjacent_sentences_before_the_next_pause(tmp_path):
    clip = {"segments": [{"words": [
        {"word": " Hallo.", "start": 0, "end": .32},
        {"word": " Welt", "start": .32, "end": .33},
        {"word": " Weiter", "start": 1, "end": 1.4},
    ]}]}
    path = tmp_path / "test.captions"
    assert subtitles.generate_studio(clip, 0, 2, path, preset="orbit_chrome")
    schedule = list(studio._schedule(json.loads(path.read_text(encoding="utf-8"))["blocks"]))
    # Use some of the silence for "Welt", preserving the following onset.
    assert [(first, end) for _, first, end in schedule] == [(0, 10), (10, 26), (30, 48)]
    # A previously saved timeline without the extra hold must still reserve
    # the last available tick for that word.
    original = [dict(block, end=stamp) for (block, _, _), stamp in zip(schedule, [.32, .33, 1.4])]
    old = list(studio._schedule(original))
    assert [(first, end) for _, first, end in old] == [(0, 9), (9, 10), (30, 42)]
    assert list(studio._frame_times(*old[1])) == [.32]


def test_render_timeout_cancels_stalled_drawing_and_encoder(tmp_path, monkeypatch):
    path = tmp_path / "test.captions"
    subtitles.generate_studio(_transcript(), 10, 11.25, path, preset="orbit_chrome")
    cancelled = []

    async def stalled(*_args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(studio, "_write_frames", stalled)
    run, _origin = studio.runner(path, (360, 640))
    with pytest.raises(subprocess.TimeoutExpired):
        run([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=.2)
    assert cancelled == [True]


async def _render_samples():
    api = pytest.importorskip("playwright.async_api")
    async with api.async_playwright() as pw:
        try:
            browser = await studio._launch(pw)
        except studio.BrowserUnavailable as error:
            pytest.skip(str(error))
        async with browser:
            page = await browser.new_page(offline=True)
            await page.goto(studio.PAGE.as_uri())
            await page.evaluate("() => window.OpenShortsCaptions.ready()")
            return {name: await _measure(page, name) for name in studio.PRESETS}


async def _measure(page, preset):
    # Every style has a visible accent distinct from both the first word and
    # a custom green highlight. The decorative switches work independently.
    return await page.evaluate("""preset => {
        const {draw, sample} = window.OpenShortsCaptions;
        const canvas = document.createElement('canvas');
        canvas.width = 360;
        canvas.height = 640;
        const ctx = canvas.getContext('2d', {willReadFrequently: true});
        function frame(time, opts={}, cue=sample) {
            draw(canvas, cue, time, {preset, ...opts});
            const data = ctx.getImageData(0,0,360,640).data;
            let ink = 0, green = 0, upperGreen = 0, outside = 0, right = 0;
            for (let i=0; i<data.length; i+=4) {
                if(data[i+3]<100) continue;
                ink++;
                const x = (i / 4) % 360, y = Math.floor(i / 1440);
                right = Math.max(x, right);
                if (x<50 || x>=310 || y>=480 || y<64) outside++;
                if (data[i+1]>data[i]+20 && data[i+1]>data[i+2]+20) {
                    green++;
                    if (y<396) upperGreen++;
                }
            }
            return {ink, green, upperGreen, outside, right};
        }
        const partial = {...sample, lines:['Ich eine', 'Bedrohung'], starts:[0,1.08,1.22]};
        // Old stored plans could point to a word in the white heading.
        // Compare accent coverage, ignoring paper grain and antialiasing.
        const tint = {color:'#00ff00', showOrbit:false, showHeart:false, showStreaks:false};
        const old = {...sample, highlight:1};
        const line = {...sample, highlight:undefined};
        return {
            old:frame(1.48,tint,old), line:frame(1.48,tint,line),
            heading:frame(.38,tint,old), neutral:frame(.38,tint,line),
            prefix:frame(.9,{},partial), prefixOff:frame(.9,{showStreaks:false},partial),
            early:frame(.1), full:frame(1.48), after:frame(2.5),
            green:frame(1.48,{color:'#00ff00'}),
            orbitOff:frame(1.48,{showOrbit:false}), heartOff:frame(1.48,{showHeart:false}),
            calm:frame(.1,{longformMode:true}), linesOff:frame(1.48,{showStreaks:false})
        };
    }""", preset)


@pytest.fixture(scope="module")
def samples():
    return asyncio.run(_render_samples())


@pytest.mark.parametrize("preset", studio.PRESETS)
def test_canvas_ink_colour_and_decoration(samples, preset):
    result = samples[preset]
    assert 0 < result["early"]["ink"] < result["full"]["ink"]
    assert result["full"]["outside"] == result["after"]["ink"] == 0
    assert result["green"]["green"] > result["full"]["green"]
    assert (result["orbitOff"]["ink"] < result["full"]["ink"]) == (preset == "orbit_chrome")
    assert (result["heartOff"]["ink"] < result["full"]["ink"]) == (preset == "candy_pop")
    assert (result["linesOff"]["ink"] < result["full"]["ink"]) == (preset == "redline")
    assert result["calm"]["ink"] > result["early"]["ink"]


@pytest.mark.parametrize("preset", studio.PRESETS)
def test_saved_upper_highlight_renders_like_a_lower_line_accent(samples, preset):
    result = samples[preset]
    assert result["heading"]["green"] == pytest.approx(result["neutral"]["green"], abs=5)
    assert result["old"]["upperGreen"] == pytest.approx(result["line"]["upperGreen"], abs=10)
    lower = lambda frame: frame["green"] - frame["upperGreen"]
    assert lower(result["line"]) > 50
    assert lower(result["old"]) == pytest.approx(lower(result["line"]), rel=.05)


def test_redline_streaks_follow_the_visible_prefix(samples):
    # At .9s only "Ich" is visible. The 65-unit decoration should sit
    # beside it at 1/3 scale, not leave a gap the width of "eine".
    result = samples["redline"]
    assert 15 < result["prefix"]["right"] - result["prefixOff"]["right"] < 35


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs FFmpeg")
def test_real_studio_burn_preserves_hook_audio_and_tail(tmp_path):
    # Launch the renderer in the same kind of synchronous worker as FastAPI.
    from concurrent.futures import ThreadPoolExecutor

    image = pytest.importorskip("PIL.Image")
    video, output = tmp_path / "in.mp4", tmp_path / "out.mp4"
    plan, hook = tmp_path / "timeline.captions", tmp_path / "hook.png"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=216x384:r=25:d=2",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=2", "-c:a", "aac", str(video),
    ], check=True)
    image.new("RGBA", (16, 16), "white").save(hook)
    subtitles.generate_studio(_transcript(), 10, 11.25, plan, preset="candy_pop",
                              show_heart=False, highlight_color="#13FF32")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            pool.submit(subtitles.burn_layers, str(video), str(output), str(plan),
                        hook_png=str(hook), hook_entrance=True).result()
        except studio.BrowserUnavailable as error:
            pytest.skip(str(error))
    streams = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,nb_frames",
        "-of", "json", str(output),
    ]))["streams"]
    assert streams[0]["nb_frames"] == "50"
    assert streams[1]["codec_type"] == "audio"
    raw = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(output), "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ])
    stride = 216 * 384
    frame = raw[25 * stride:26 * stride]
    assert frame[8 * 216 + 8] > 200
    assert max(frame[180 * 216:]) > 200
    assert max(raw[-stride + 180 * 216:]) < 40
