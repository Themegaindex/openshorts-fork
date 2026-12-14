import pytest

from short_selection import ShortSearch
from shorts_worker import _on_edit
from render_planning import decide_scene_layout_detailed


EDITS = [{"start": 80, "end": 100}, {"start": 10, "end": 45}, {"start": 80, "end": 100}]


def test_split_preference_still_needs_two_distinct_people():
    solo = [(100, 50, 20, 20)]
    pair = solo + [(700, 50, 20, 20)]
    frames = [pair, solo, pair, solo, solo]
    assert decide_scene_layout_detailed(frames, 1000).strategy != "SPLIT"
    assert decide_scene_layout_detailed(frames, 1000, "split").strategy == "SPLIT"
    assert decide_scene_layout_detailed([solo] * 5, 1000, "split").strategy == "TRACK"


def _words(end=160):
    return [{"w": f" w{i}", "s": i, "e": i + .8} for i in range(end)]


def test_blocked_ranges_use_original_seconds_across_all_sources_and_replays():
    used = [[45, 50], [120, 139]]
    assert ShortSearch("original", EDITS, 160, used).available == [(0, 45), (50, 120), (139, 160)]
    assert ShortSearch("unused", EDITS, 160, used).available == [(50, 80), (100, 120), (139, 160)]
    search = ShortSearch("long", EDITS, 75, [[85, 95]])
    assert search.available == [(15, 60)]
    assert search.source_ranges(17, 48) == [(97, 100), (10, 38)]
    assert search.source_ranges(56, 71) == [(81, 96)]
    with pytest.raises(ValueError):
        ShortSearch("unused", [], 160, [])


def test_remapped_transcript_is_edit_relative_including_the_repeat():
    transcript = {"language": "de", "segments": [{"words": [
        {"word": w["w"], "start": w["s"], "end": w["e"]} for w in _words()
    ]}]}
    mapped = _on_edit(transcript, EDITS)
    words = [w for s in mapped["segments"] for w in s["words"]]
    assert [w["start"] for w in words] == list(range(75))
    assert words[0]["word"] == words[55]["word"] == " w80"
    assert words[20]["word"] == " w10"
    assert all(s["end"] - s["start"] < 10 for s in mapped["segments"])
    assert transcript["segments"][0]["words"][0]["start"] == 0


def test_unused_windows_are_intersected_before_shortlisting():
    search = ShortSearch("unused", EDITS, 160, [[110, 125]], length="30-60")
    windows = {key: {"start": start, "end": start + 20}
               for key, start in [("used", 12), ("a", 50), ("b", 133)]}
    details = search.details([{"id": key} for key in windows], windows, _words(), 2)
    assert [(w["start"], w["end"]) for w in details] == [(45, 80), (125, 160)]
    assert all(w["min_seconds"] == 30 and w["max_seconds"] == 60 for w in details)
    assert all(w["start"] <= word["s"] < w["end"] for w in details for word in w["words"])


def test_unique_strongest_ranges_across_a_replayed_cold_open():
    search = ShortSearch("long", EDITS, 75, [])
    highlights = [{"predicted_score": score, "start": start, "end": end}
                  for score, start, end in [(80, 1, 18), (95, 56, 73), (91, 23, 40)]]
    selected = search.select(highlights, [{"start": 0, "end": 75}], _words(75), 75, 10)
    assert [c["predicted_score"] for c in selected] == [95, 91]
    assert selected[0]["source_ranges"] == [(80.9, 97.9)]


@pytest.mark.parametrize("length,minimum,maximum", [
    ("15-30", 15, 30), ("30-60", 30, 60), ("auto", 15, 60),
])
def test_enforces_duration_and_count_after_word_snap(length, minimum, maximum):
    search = ShortSearch("original", [], 160, [], length, 1)
    highlights = [{"start": 2, "end": 58, "predicted_score": 50},
                  {"start": 90, "end": 113, "predicted_score": 98}]
    selected = search.select(highlights, [{"start": 0, "end": 160}], _words(), 160, 10)
    assert len(selected) == 1
    assert selected[0]["predicted_score"] == 98
    assert minimum <= round(selected[0]["end"] - selected[0]["start"], 3) <= maximum


def test_never_reintroduces_a_blocked_range_during_snap():
    search = ShortSearch("original", [], 160, [(0, 50)])
    clip, = search.select([{"start": 50, "end": 68, "predicted_score": 98}],
                          [{"start": 50, "end": 160}], _words(), 160, 10)
    assert clip["start"] >= 50


@pytest.mark.parametrize("a,b", [(30, 60), (30.12, 60.12)])
def test_exactly_one_free_interval_of_minimum_length_is_usable(a, b):
    search = ShortSearch("unused", [{"start": 0, "end": a}], 90, [[b, 90]], "30-60")
    windows = search.details([{"id": "test"}], {"test": {"start": 0, "end": 90}}, _words(90), 1)
    clip, = search.select([{"start": a, "end": b, "predicted_score": 95}], windows, _words(90), 90, 1)
    assert clip["source_ranges"] == [(a, b)]


def test_ignore_relative_times_for_known_window_and_respect_server_cap():
    search = ShortSearch("original", [], 540, [], count=10)
    windows = [{"id": "a", "start": 0, "end": 110}, {"id": "b", "start": 400, "end": 530}]
    clips = [{"source_window_id": "b", "start": 10, "end": 28, "predicted_score": 100},
             {"source_window_id": "a", "start": 40, "end": 72, "predicted_score": 93},
             {"source_window_id": "b", "start": 412, "end": 440, "predicted_score": 90}]
    clip, = search.select(clips, windows, _words(540), 540, 1)
    assert clip["predicted_score"] == 93
