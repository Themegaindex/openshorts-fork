import os
import re
import subprocess
import sys
import math
import colorsys
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from video_formats import EVEN_PAD_FILTER
import caption_fonts
import caption_placement
import studio_captions
import video_encoding
import whisper_runtime


_STDIO_CONFIGURED = False

def get_whisper_config():
    """Resolved faster-whisper config shared by every transcription path.

    WHISPER_DEVICE=auto picks CUDA when CTranslate2 sees a GPU;
    WHISPER_MODEL/WHISPER_COMPUTE override the defaults.
    """
    return whisper_runtime.resolve_whisper_config()


# Decode params shared by both transcription paths. condition_on_previous_text
# is off to avoid repetition/hallucination loops; vad_filter drops silence.
WHISPER_TRANSCRIBE_PARAMS = {
    "beam_size": 5,
    "vad_filter": True,
    "condition_on_previous_text": False,
    "word_timestamps": True,
}


def remap_transcript_segments(transcript, selected_segments):
    """Map source transcript words onto a concatenated long-form timeline.

    Long-form renders stitch several discontinuous source ranges together. A
    normal clip subtitle call can subtract one ``clip_start`` value, but that
    would put every range after the first at the wrong time. This helper copies
    the words contained in each selected source range and shifts them by that
    range's position in the assembled output. Overlapping source ranges are
    deliberately preserved: a cold open may repeat material used later.

    Returns ``(transcript, duration)`` where the transcript uses output-relative
    timestamps and duration is the expected assembled timeline length.
    """
    # "text" is the full transcript of the whole source; it must be rebuilt
    # from the mapped words, otherwise callers that serialize the transcript
    # (Auto Edit's prompt) ship the entire source text with every clip.
    remapped = {
        key: value
        for key, value in (transcript.items() if isinstance(transcript, dict) else [])
        if key not in ("segments", "text")
    }
    remapped["segments"] = []

    source_words = []
    if isinstance(transcript, dict):
        for transcript_segment in transcript.get("segments", []):
            if not isinstance(transcript_segment, dict):
                continue
            words = transcript_segment.get("words", [])
            if isinstance(words, list):
                source_words.extend(word for word in words if isinstance(word, dict))

    output_offset = 0.0
    for selected in selected_segments if isinstance(selected_segments, list) else []:
        if not isinstance(selected, dict):
            continue
        try:
            source_start = float(selected.get("start"))
            source_end = float(selected.get("end"))
        except (TypeError, ValueError):
            continue
        if (
            not math.isfinite(source_start)
            or not math.isfinite(source_end)
            or source_end <= source_start
        ):
            continue

        duration = source_end - source_start
        mapped_words = []
        for source_word in source_words:
            try:
                word_start = float(source_word.get("start"))
                word_end = float(source_word.get("end"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(word_start) or not math.isfinite(word_end):
                continue
            if word_end <= source_start or word_start >= source_end:
                continue

            clipped_start = min(source_end, max(source_start, word_start))
            clipped_end = min(source_end, max(clipped_start, word_end))
            mapped_word = dict(source_word)
            # Subtract first so the first token of an edit lands exactly on
            # the cut, even when output_offset is a fractional second.
            mapped_word["start"] = output_offset + (clipped_start - source_start)
            mapped_word["end"] = output_offset + (clipped_end - source_start)
            if not mapped_words and remapped["segments"]:
                # A cut can begin on a Whisper continuation fragment.
                mapped_word["word"] = " " + str(mapped_word.get("word", "")).lstrip()
            mapped_words.append(mapped_word)

        remapped["segments"].append({
            "start": output_offset,
            "end": output_offset + duration,
            "text": " ".join(
                str(word.get("word", "")).strip()
                for word in mapped_words
                if str(word.get("word", "")).strip()
            ),
            "words": mapped_words,
        })
        output_offset += duration

    remapped["text"] = " ".join(
        segment["text"] for segment in remapped["segments"] if segment["text"]
    ).strip()
    return remapped, output_offset


def merge_continuation_words(words):
    """Merge faster-whisper continuation fragments into their base word.

    faster-whisper marks a word boundary with a LEADING SPACE on each token.
    Compound-word fragments (e.g. "-Kanal.", ".200") arrive WITHOUT a leading
    space and belong to the preceding word. Without merging, "YouTube" and
    "-Kanal." get space-joined into "YouTube -Kanal." or split across subtitle
    blocks. We concatenate such fragments onto the previous word and extend its
    end time. Normal words keep their leading space, so real word boundaries
    (e.g. "ich habe") are never glued together.

    Returns a new list; the input dicts are not mutated.
    """
    merged = []
    for word in words:
        text = word.get("word", "")
        if merged and isinstance(text, str) and text and not text.startswith(" "):
            prev = merged[-1]
            prev["word"] = f"{prev.get('word', '')}{text}"
            if word.get("end") is not None:
                prev["end"] = word["end"]
        else:
            merged.append(dict(word))
    return merged


def _configure_stdio():
    global _STDIO_CONFIGURED
    if _STDIO_CONFIGURED:
        return
    _STDIO_CONFIGURED = True
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if not stream or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _log(message):
    _configure_stdio()
    stream = sys.stdout
    text = str(message)
    try:
        stream.write(text + "\n")
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        safe_text = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        stream.write(safe_text + "\n")
    stream.flush()


def _escape_ffmpeg_filter_value(value):
    """Escape a path/value for use inside a quoted FFmpeg filter argument."""
    return value.replace('\\', '/').replace(':', '\\:').replace("'", "\\'")


def _normalize_subtitle_word(value):
    return " ".join(str(value or "").split())


def transcribe_audio(video_path):
    """
    Transcribe audio from a video file using faster-whisper.
    Returns transcript in the same format as main.py for compatibility.
    """
    _log(f"🎙️  Transcribing audio from: {video_path}")

    segments, info, _cfg = whisper_runtime.run_whisper(
        video_path, WHISPER_TRANSCRIBE_PARAMS, log=_log,
    )

    transcript = {
        "segments": [],
        "language": info.language
    }

    for segment in segments:
        seg_data = {
            "start": segment.start,
            "end": segment.end,
            "text": segment.text,
            "words": []
        }
        if segment.words:
            # Keep the leading-space boundary signal, then merge continuation
            # fragments so compound words stay intact (see merge_continuation_words).
            raw_words = [
                {"word": word.word, "start": word.start, "end": word.end}
                for word in segment.words
            ]
            seg_data["words"] = merge_continuation_words(raw_words)
        transcript["segments"].append(seg_data)

    _log(f"✅ Transcription complete. Language: {info.language}")
    return transcript


def generate_srt_from_video(video_path, output_path, max_chars=20, max_duration=2.0,
                            style="classic", hook_variant_paths=None, **style_opts):
    """
    Transcribe a video and generate a subtitle file directly (SRT, or karaoke
    ASS when style="karaoke"). Used for dubbed videos without a transcript.
    A Classic style with a ``placement`` (portrait frame) is written as ASS,
    because SRT cannot carry per-block positions. ``hook_variant_paths``
    ({slot: path}) also writes, from the same transcription, the variants
    that keep a slot free for a hook there.
    """
    transcript = transcribe_audio(video_path)

    # Get video duration to use as clip_end
    import cv2
    cap = cv2.VideoCapture(video_path)
    fps = cap.get(cv2.CAP_PROP_FPS)
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = frame_count / fps if fps else 0
    cap.release()

    def write(path, opts):
        if opts.get("preset") in studio_captions.PRESETS:
            return generate_studio(transcript, 0, duration, path, **opts)
        if style == "karaoke":
            return generate_ass(transcript, 0, duration, path, max_chars, max_duration, **opts)
        if opts.get("placement") is not None:
            return generate_classic_ass(
                transcript, 0, duration, path, max_chars, max_duration, **opts,
            )
        return generate_srt(transcript, 0, duration, path, max_chars, max_duration)

    written = write(output_path, style_opts)
    placement = style_opts.get("placement")
    if written and placement is not None:
        for slot, path in (hook_variant_paths or {}).items():
            write(path, {**style_opts, "placement": placement.with_hook(slot)})
    return written


def _clip_words(transcript, clip_start, clip_end):
    """
    Flatten, deduplicate and clip transcript words, returning clip-relative
    timestamps shared by all subtitle layouts.

    Continuation fragments are merged defensively here too, because transcripts
    from old jobs on disk store unmerged tokens (the leading space is still
    present, so the boundary signal survives).
    """
    try:
        clip_start = float(clip_start)
        clip_end = float(clip_end)
    except (TypeError, ValueError):
        return []
    if not math.isfinite(clip_start) or not math.isfinite(clip_end) or clip_end <= clip_start:
        return []

    flat_words = []
    for segment in transcript.get('segments', []):
        segment_words = segment.get('words', []) if isinstance(segment, dict) else []
        if isinstance(segment_words, list):
            flat_words.extend(segment_words)

    # Old or merged transcript files can contain out-of-order/repeated tokens.
    # Normalize the timeline once before block building so every subtitle path
    # receives sorted, clipped and de-duplicated word data.
    timeline = []
    for order, word_info in enumerate(flat_words):
        if not isinstance(word_info, dict):
            continue
        try:
            start = float(word_info.get('start'))
            end = float(word_info.get('end'))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            continue
        if end <= clip_start or start >= clip_end:
            continue
        raw_word = str(word_info.get('word', ''))
        if not _normalize_subtitle_word(raw_word):
            continue
        start = min(clip_end, max(clip_start, start))
        end = min(clip_end, max(start, end))
        timeline.append({"word": raw_word, "start": start, "end": end, "_order": order})

    timeline.sort(key=lambda item: (item['start'], item['end'], item['_order']))
    deduped = []
    for item in timeline:
        key = _normalize_subtitle_word(item['word']).casefold()
        duplicate = any(
            key == previous['_key']
            and abs(item['start'] - previous['start']) <= 0.020
            and abs(item['end'] - previous['end']) <= 0.020
            for previous in deduped[-4:]
        )
        if duplicate:
            continue
        item['_key'] = key
        deduped.append(item)

    flat_words = merge_continuation_words(deduped)

    words = []
    for index, word_info in enumerate(flat_words):
        cleaned_word = _normalize_subtitle_word(word_info.get('word', ''))
        if not cleaned_word:
            continue
        start = max(0.0, word_info['start'] - clip_start)
        end = max(start, word_info['end'] - clip_start)
        # A zero-length final token otherwise disappears entirely. Give it one
        # ASS tick when room exists; adjacent words still share their boundary.
        if end <= start:
            end = min(clip_end - clip_start, start + 0.01)
        words.append({'word': cleaned_word, 'start': start, 'end': end})

    # Whisper occasionally overlaps adjacent word timestamps. Inside one block
    # the next start already wins, but at a line/block boundary the previous
    # word's raw end used to overlap the next Dialogue event. Clamp each end to
    # the following start so the whole clip is globally non-overlapping.
    for index in range(len(words) - 1):
        next_start = words[index + 1]['start']
        words[index]['end'] = max(
            words[index]['start'],
            min(words[index]['end'], next_start),
        )

    return words


def _collect_word_blocks(transcript, clip_start, clip_end, max_chars=20, max_duration=2.0,
                         fits=None):
    """Greedy SRT/ASS grouping, including the portrait line limit."""
    words = _clip_words(transcript, clip_start, clip_end)
    blocks = []
    current_block = []
    block_start = None

    for word in words:
        if not current_block:
            current_block = [word]
            block_start = word['start']
            continue

        current_text_len = sum(len(w['word']) + 1 for w in current_block)
        duration = word['end'] - block_start

        if (current_text_len + len(word['word']) > max_chars or duration > max_duration
                or (fits is not None and not fits(current_block + [word]))):
            blocks.append(current_block)
            current_block = [word]
            block_start = word['start']
        else:
            current_block.append(word)

    if current_block:
        blocks.append(current_block)
    return blocks


def generate_studio(transcript, clip_start, clip_end, output_path, **options):
    """Keep short spoken phrases together without bridging a pause."""
    words = _clip_words(transcript, clip_start, clip_end)
    if not words:
        return False
    return studio_captions.write_plan(words, output_path, duration=float(clip_end) - float(clip_start),
                                      **options)


def generate_srt(transcript, clip_start, clip_end, output_path, max_chars=20, max_duration=2.0):
    """
    Generates an SRT file from the transcript for a specific time range.
    Groups words into short lines suitable for vertical video.
    """
    blocks = _collect_word_blocks(transcript, clip_start, clip_end, max_chars, max_duration)
    if not blocks:
        return False

    srt_content = ""
    for index, block in enumerate(blocks, 1):
        text = " ".join(w['word'] for w in block).strip()
        srt_content += format_srt_block(index, block[0]['start'], block[-1]['end'], text)

    # Write UTF-8 with BOM so Windows/FFmpeg subtitle readers reliably detect Unicode text.
    with open(output_path, 'w', encoding='utf-8-sig') as f:
        f.write(srt_content)

    return True


def _ass_centiseconds(seconds):
    """Round seconds to an integer ASS tick with correct second/minute carry."""
    try:
        value = Decimal(str(seconds))
    except (InvalidOperation, TypeError, ValueError):
        value = Decimal(0)
    value = max(Decimal(0), value)
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _format_ass_centiseconds(total_centiseconds):
    total_centiseconds = max(0, int(total_centiseconds))
    total_seconds, centis = divmod(total_centiseconds, 100)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def _ass_time(seconds):
    """Format seconds as ASS timestamp H:MM:SS.cc (centiseconds)."""
    return _format_ass_centiseconds(_ass_centiseconds(seconds))


def _hex_to_ass_inline_color(hex_color, fallback="FFFFFF"):
    """Convert #RRGGBB to the &HBBGGRR& form used by inline \\c override tags."""
    hex_digits = str(hex_color or "").lstrip('#')
    if not _HEX_COLOR_RE.match(hex_digits):
        hex_digits = fallback
    r = hex_digits[0:2]
    g = hex_digits[2:4]
    b = hex_digits[4:6]
    return f"&H{b}{g}{r}&".upper()


def _escape_ass_text(text):
    """Neutralize characters that would start ASS override blocks."""
    return str(text).replace('\\', '/').replace('{', '(').replace('}', ')')


def _dim_hex_color(hex_color, opacity, fallback="FFFFFF"):
    """Fully-opaque 'dimmed' variant of a color (scaled toward black).

    Dimming via alpha looks muddy in ASS: libass draws the outline as a
    filled shape UNDER the fill, so a semi-transparent white fill blends
    with its own black outline into dark grey. Scaling the RGB instead
    keeps the text crisp on every player."""
    hex_digits = str(hex_color or "").lstrip('#')
    if not _HEX_COLOR_RE.match(hex_digits):
        hex_digits = fallback
    # Gentle curve: even strong dimming stays a readable light silver, matching
    # the airy look of browser-alpha dimming over bright video.
    factor = 0.5 + 0.5 * _clamp_number(opacity, 0.05, 1.0, 1.0)
    r = min(255, round(int(hex_digits[0:2], 16) * factor))
    g = min(255, round(int(hex_digits[2:4], 16) * factor))
    b = min(255, round(int(hex_digits[4:6], 16) * factor))
    return f"{r:02X}{g:02X}{b:02X}"


_NEON_SWEEP_PALETTE = (
    "18F8F4",  # CapCut turquoise
    "19FF43",  # laser green
    "FF2038",  # hot red
)


# Calibrated against the CapCut references and a full-resolution 1214 x 2160
# render. ASS blur values are expressed on the 162 x 288 script canvas, so the
# old 70/28 radii expanded into hundreds of output pixels: opaque copies made
# the glyphs unreadably soft, while reducing their opacity made the light all
# but disappear. These tighter, brighter copies keep the energy close enough
# to read as neon, with an unblurred tube stacked above them for sharp edges.
# Ordered widest-first, so the index doubles as the stacking order. Rainbow
# Word and Neon Sweep intentionally share this exact geometry.
_SIGNATURE_GLOW_LAYERS = (
    # border, blur, fill alpha, outline alpha
    ("0.0", "22.0", "73", "FF"),
    ("0.0", "8.0", "1A", "FF"),
    ("0.0", "3.0", "00", "FF"),
    ("0.12", "0.0", "00", "18"),
)

# Keep both signature presets on the approved sharp-neon calibration. ASS
# alpha is inverted: 73/1A/00 are roughly 55%/90%/100% opacity.
_NEON_SWEEP_GLOW_LAYERS = _SIGNATURE_GLOW_LAYERS

# White words need the same bloom/corona/core structure as the active colour.
# Complementary masks keep the white copies away from active coloured glyphs,
# so all four stages can glow without washing out the karaoke sweep.
_NEON_SWEEP_WHITE_GLOW_INDICES = (0, 1, 2, 3)

# Rainbow Word desaturates the two middle stages slightly; the source preview
# shows a marginally cooler corona around a fully saturated core.
_RAINBOW_GLOW_SATURATIONS = (1.00, 0.98, 0.98, 1.00)

# Neon Tube: pale hot core, thin colour rim, crisp dark contour, colour glow
# outside that contour. Neon Sweep puts same-colour glow directly on the
# letter edge, which flattens the edge contrast (measured luma step at the
# edge: white 103 -> 40, cyan 57 -> 13). The dark contour here keeps that
# step above 250 for white words while the active words still glow.
# Bottom layer first. "spoken" = the cumulative active prefix, "idle" = the
# remaining white words. Blur radii are tuned for a 1920 px high frame and
# get rescaled, because libass applies \blur in output pixels (measured: the
# same 17 px edge at 1080x1920 and 2160x3840). \bord already scales.
_NEON_TUBE_LAYERS = (
    # words, border, blur, fill, outline, fill alpha, outline alpha
    ("all", "1.6", 4.0, "000000", "000000", "40", "40"),      # soft dark field
    ("spoken", "1.2", 8.0, "colour", "colour", "30", "30"),   # neon glow
    ("all", "0.85", 0.6, "000000", "000000", "00", "20"),     # crisp dark contour
    ("spoken", "0.4", 0.4, "tint", "colour", "00", "00"),     # pale core, colour rim
    ("idle", "0", 0.0, "FFFFFF", "FFFFFF", "00", "FF"),       # plain white words
)
_NEON_TUBE_BLUR_REFERENCE_HEIGHT = 1920
# Share of white mixed into the core, so the letter reads as a lit tube.
_NEON_TUBE_CORE_WHITE = 0.5

# How far each preset draws past its glyphs: the widest outline in script
# units and the widest blur in output pixels (Neon Tube's at 1920 px height).
# Portrait placement keeps outline and glow inside the safe zone too.
_SIGNATURE_INK = max(float(layer[0]) for layer in _SIGNATURE_GLOW_LAYERS)
_SIGNATURE_BLUR = max(float(layer[1]) for layer in _SIGNATURE_GLOW_LAYERS)
_NEON_TUBE_INK = max(float(layer[1]) for layer in _NEON_TUBE_LAYERS)
_NEON_TUBE_BLUR = max(float(layer[2]) for layer in _NEON_TUBE_LAYERS)
# Karaoke's Glow effect blurs the active word's outline by this much.
_KARAOKE_GLOW_BLUR = 4

# Horizontal glyph scaling per signature preset (ASS \fscx, in percent).
_NEON_SWEEP_SCALE_X = 104
_NEON_TUBE_SCALE_X = 104
_RAINBOW_SCALE_X = 88

# Signature script canvas. 162 x 288 is exactly 9:16 and scales cleanly to
# 1080x1920. The side margins are what libass wraps inside, so they are also
# the budget our own line breaking has to respect.
SIGNATURE_PLAY_RES_X = 162
SIGNATURE_PLAY_RES_Y = 288
SIGNATURE_SIDE_MARGIN = 8
SIGNATURE_BOTTOM_MARGIN = 28

# Average advance width of one uppercase glyph, as a fraction of the font size
# (before \fscx). Calibrated against real libass renders at 1080x1920 using
# German uppercase caption lines: the 95th percentile is 0.54 for Arial Black,
# 0.62 for Verdana and 0.42 for Impact. We use the widest of them, because
# underestimating only costs a little density while overestimating would let
# libass re-wrap a line — and Neon Sweep's per-line highlight mask assumes the
# line breaks it emitted are the ones that actually get rendered.
SIGNATURE_GLYPH_WIDTH_RATIO = 0.62

# Never fall below this, even at the largest font size: a one or two character
# budget would shred every word into unreadable fragments.
SIGNATURE_MIN_LINE_CHARS = 5


def _signature_final_fontsize(fontsize):
    """Font size the signature style actually renders at (see the header)."""
    return max(10, int(_clamp_number(fontsize, 10, 200, 24) * 0.9))


def _signature_line_budget(final_fontsize, horizontal_scale=100):
    """How many characters fit on one line at this size, in script units.

    The old renderer used a hard-coded 16 regardless of font size, while the
    header disabled libass' own wrapping — so large sizes ran straight off both
    edges of the frame. Deriving the budget keeps every size inside the canvas.
    """
    usable = SIGNATURE_PLAY_RES_X - 2 * SIGNATURE_SIDE_MARGIN
    per_char = final_fontsize * SIGNATURE_GLYPH_WIDTH_RATIO * (horizontal_scale / 100.0)
    if per_char <= 0:
        return SIGNATURE_MIN_LINE_CHARS
    return max(SIGNATURE_MIN_LINE_CHARS, int(usable / per_char))


# Portrait captions keep their words whole: a word too wide for the line
# shrinks its whole block evenly, down to PORTRAIT_MIN_BLOCK_SCALE. A word
# that still does not fit is split into two pieces, and the block shrinks
# further until both fit, but never below PORTRAIT_FLOOR_BLOCK_SCALE: only
# below that does a word take a third line (it stays inside the safe zone).
# A word of a joined or right-to-left script is never split; below the floor
# it reaches into the side margin. A block is at most this many lines high.
PORTRAIT_MIN_BLOCK_SCALE = 0.70
PORTRAIT_FLOOR_BLOCK_SCALE = 0.35
PORTRAIT_MAX_BLOCK_LINES = 2


class _PortraitLayout:
    """Width-based line breaking and block scale for portrait captions.

    Widths are script x-units of the header canvas, from the real advance
    widths of the face libass draws (caption_fonts), so a word that fits the
    line at the chosen size stays whole. ``peak`` is how much an effect
    briefly widens the active word (Pop, Bounce).
    """

    def __init__(self, font_name, fontsize, usable, glyph_scale, scale_x=100,
                 peak=1.0, uppercase=False, band_height=0.0):
        self.font_name = font_name
        self.usable = usable
        self.unit = fontsize * glyph_scale * scale_x / 100.0
        self.peak = peak
        self.uppercase = uppercase
        # Height of a full block as a share of the frame (the face rule).
        self.band_height = band_height

    def display(self, word):
        """The text libass draws for one transcript word."""
        text = _escape_ass_text(word)
        return text.upper() if self.uppercase else text

    def width(self, text, scale=1.0):
        return caption_fonts.text_width(text, self.font_name) * self.unit * scale

    def _word_width(self, text, scale):
        return self.width(text, scale) * self.peak

    def scale_for(self, texts):
        """Block scale: 1.0 when every word fits, else just small enough for
        the widest one, down to PORTRAIT_MIN_BLOCK_SCALE. A word too wide even
        then fits as two pieces (or whole, if it must not be split) at a
        smaller scale, never below PORTRAIT_FLOOR_BLOCK_SCALE."""
        widest = max((self._word_width(text, 1.0) for text in texts), default=0.0)
        if widest <= self.usable:
            return 1.0
        scale = _floor_scale(self.usable / widest)
        if scale >= PORTRAIT_MIN_BLOCK_SCALE:
            return scale
        needed = PORTRAIT_MIN_BLOCK_SCALE
        for text in texts:
            if self._word_width(text, PORTRAIT_MIN_BLOCK_SCALE) <= self.usable:
                continue
            pieces = self._halves(text) if caption_fonts.can_split(text) else [text]
            widest_piece = max(self._word_width(piece, 1.0) for piece in pieces)
            needed = min(needed, _floor_scale(self.usable / widest_piece))
        return max(PORTRAIT_FLOOR_BLOCK_SCALE, needed)

    def _halves(self, text):
        """Two pieces of about equal width, never cut before a combining mark
        or a format character, or after a zero-width joiner."""
        cuts = [
            index for index in range(1, len(text))
            if unicodedata.category(text[index]) not in ("Mn", "Me", "Cf")
            and text[index - 1] != "\u200d"
        ]
        if not cuts:
            return [text]
        best = min(cuts, key=lambda index: max(self.width(text[:index]), self.width(text[index:])))
        return [text[:best], text[best:]]

    def segments(self, text, scale):
        """A word as one piece, or two pieces of about equal width when it is
        wider than the line at ``scale``. A word of a joined or right-to-left
        script stays whole. Only below PORTRAIT_FLOOR_BLOCK_SCALE does a word
        need more pieces."""
        if self._word_width(text, scale) <= self.usable or not caption_fonts.can_split(text):
            return [text]
        halves = self._halves(text)
        if all(self._word_width(part, scale) <= self.usable for part in halves):
            return halves
        for count in range(3, len(text) + 1):
            size = math.ceil(len(text) / count)
            parts = [text[index:index + size] for index in range(0, len(text), size)]
            if all(self._word_width(part, scale) <= self.usable for part in parts):
                return parts
        return list(text)

    def line_indices(self, texts, scale, limit=None):
        """Greedy line per word, like _wrap_line_indices. The later pieces of
        a split word take extra lines of their own."""
        limit = self.usable if limit is None else limit
        space = self.width(" ", scale)
        indices = []
        line = 0
        current = 0.0
        for text in texts:
            parts = self.segments(text, scale)
            first = self._word_width(parts[0], scale)
            gap = space if current else 0.0
            if current and current + gap + first > limit:
                line += 1
                current = first
            else:
                current += gap + first
            indices.append(line)
            for part in parts[1:]:
                current = self._word_width(part, scale)
        return indices

    def balanced_line_indices(self, texts, scale):
        """The tightest line width that still needs the same number of lines,
        so "full / leftover" becomes two even lines (see
        _balanced_line_indices)."""
        indices = self.line_indices(texts, scale)
        if not indices or indices[-1] == 0:
            return indices
        low, high = 0.0, self.usable
        for _ in range(24):
            middle = (low + high) / 2
            candidate = self.line_indices(texts, scale, limit=middle)
            if candidate[-1] == indices[-1]:
                indices, high = candidate, middle
            else:
                low = middle
        return indices

    def line_count(self, texts, scale):
        if not texts:
            return 0
        extra = sum(len(self.segments(text, scale)) - 1 for text in texts)
        return self.line_indices(texts, scale)[-1] + 1 + extra

    def fits(self, words):
        """Whether these transcript words make a block of at most
        PORTRAIT_MAX_BLOCK_LINES lines (for _collect_word_blocks)."""
        texts = [self.display(word['word']) for word in words]
        return self.line_count(texts, self.scale_for(texts)) <= PORTRAIT_MAX_BLOCK_LINES

    def block_scale(self, block):
        return self.scale_for([self.display(word['word']) for word in block])


def _band_height(geometry, safe_zone, fontsize, play_res_y):
    """Share of the frame height a block of PORTRAIT_MAX_BLOCK_LINES lines
    covers, outline and glow included (the bottom margin holds their reach)."""
    reach = max(0.0, geometry[caption_placement.SLOT_BOTTOM].margin_v - safe_zone.bottom * play_res_y)
    return (PORTRAIT_MAX_BLOCK_LINES * fontsize + 2 * reach) / play_res_y


def _floor_scale(value):
    """A block scale rounded down to thousandths, so the text still fits."""
    return math.floor(value * 1000) / 1000


def _scale_percent(scale, base=100):
    """\\fscx/\\fscy value for ``base`` percent shrunk by a block scale."""
    return f"{base * scale:.1f}".rstrip("0").rstrip(".")


def _signature_portrait(placement, font_name, fontsize, horizontal_scale, play_res_x,
                        ink, blur_px):
    """Slot geometry and layout of a signature preset on a portrait frame.

    The layout measures lines between the safe side margins on the header's
    own canvas, so libass never re-wraps the lines we break. None without a
    placement (not portrait): the legacy budget then applies.
    """
    if placement is None:
        return None
    geometry = caption_placement.slot_geometry(
        placement.safe_zone, play_res_x, SIGNATURE_PLAY_RES_Y, ink,
        blur_px=blur_px, frame_size=placement.frame_size,
    )
    final_fontsize = _signature_final_fontsize(fontsize)
    layout = _PortraitLayout(
        _sanitize_font_name(font_name), final_fontsize,
        caption_placement.usable_width(geometry, play_res_x),
        caption_placement.glyph_scale_x(placement.frame_size, play_res_x, SIGNATURE_PLAY_RES_Y),
        scale_x=horizontal_scale, uppercase=True,
        band_height=_band_height(geometry, placement.safe_zone, final_fontsize, SIGNATURE_PLAY_RES_Y),
    )
    return geometry, layout


def _slot_style_lines(style_body, geometry, encoding=1):
    """One ASS style per caption slot, identical except for alignment and
    margins. ``style_body`` holds every field from Fontname to Shadow."""
    return "".join(
        f"Style: {caption_placement.SLOT_STYLE_NAMES[slot]},{style_body},"
        f"{slot_geometry.alignment},{slot_geometry.margin_l},{slot_geometry.margin_r},"
        f"{slot_geometry.margin_v},{encoding}\n"
        for slot, slot_geometry in geometry.items()
    )


def _block_style(placement, block, default_style, layout=None):
    """Style name for every event of one block: its slot, fixed for the
    whole block so it never jumps mid-sentence."""
    if placement is None or not block:
        return default_style
    slot = placement.slot_for_block(
        block[0]['start'], block[-1]['end'], layout.band_height if layout else 0.0,
    )
    return caption_placement.SLOT_STYLE_NAMES[slot]


def _write_ass_file(output_path, header, events):
    """Write a complete ASS document with Windows-friendly Unicode encoding."""
    if not events:
        return False
    with open(output_path, 'w', encoding='utf-8-sig') as f:
        f.write(header + "\n".join(events) + "\n")
    return True


def _signature_ass_header(font_name, fontsize, alignment,
                          play_res_x=SIGNATURE_PLAY_RES_X, geometry=None):
    """ASS canvas/style shared by the CapCut-grade signature presets.

    PlayResX is explicit because libass otherwise chooses a landscape-oriented
    fallback on some installations. A 162x288 script canvas is exactly 9:16
    and scales cleanly to 1080x1920 as well as other vertical resolutions.
    Neon Tube widens it to the frame aspect (see _signature_play_res_x).
    ``geometry`` (portrait placement) replaces the one Signature style with
    one style per caption slot.
    """
    align_map = {'top': 8, 'middle': 5, 'bottom': 2}
    ass_alignment = align_map.get(str(alignment).lower(), 2)
    safe_font = _sanitize_font_name(font_name)
    final_fontsize = _signature_final_fontsize(fontsize)
    style_body = (
        f"{safe_font},{final_fontsize},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,1.2,0"
    )
    if geometry is None:
        styles = (
            f"Style: Signature,{style_body},"
            f"{ass_alignment},{SIGNATURE_SIDE_MARGIN},{SIGNATURE_SIDE_MARGIN},"
            f"{SIGNATURE_BOTTOM_MARGIN},1\n"
        )
    else:
        styles = _slot_style_lines(style_body, geometry)
    # WrapStyle 0 (smart wrapping) is a safety net, not the primary mechanism:
    # the renderers still emit their own \N breaks so the per-line highlight
    # mask stays deterministic. But should a line still overflow — an unusually
    # wide font, a language with longer words — libass now wraps it instead of
    # running it off both edges of the frame, which is what WrapStyle 2 did.
    return (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {play_res_x}\n"
        f"PlayResY: {SIGNATURE_PLAY_RES_Y}\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "YCbCr Matrix: TV.709\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"{styles}"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )


def _quantized_block_boundaries(block):
    """Return monotonically increasing ASS centisecond boundaries for a block."""
    boundaries = [_ass_centiseconds(block[0]['start'])]
    boundaries.extend(_ass_centiseconds(word['start']) for word in block[1:])
    boundaries.append(_ass_centiseconds(block[-1]['end']))
    for index in range(1, len(boundaries)):
        boundaries[index] = max(boundaries[index], boundaries[index - 1])
    return boundaries


def _word_display_segments(word, max_segment_chars):
    """Split exceptional long words into balanced visual-only line segments."""
    text = str(word)
    max_segment_chars = max(1, int(max_segment_chars))
    if len(text) <= max_segment_chars:
        return [text]
    segment_count = max(2, math.ceil(len(text) / max_segment_chars))
    segment_size = math.ceil(len(text) / segment_count)
    return [text[index:index + segment_size] for index in range(0, len(text), segment_size)]


def _wrap_line_indices(words, limit, max_line_chars):
    """Greedy line assignment after long-word visual wrapping."""
    indices = []
    line = 0
    width = 0
    for word in words:
        segments = _word_display_segments(word, max_line_chars)
        first = len(segments[0])
        gap = 1 if width else 0
        if width and width + gap + first > limit:
            line += 1
            width = first
        else:
            width += gap + first
        indices.append(line)
        # A word long enough to be split itself continues on its last segment.
        for segment in segments[1:]:
            width = len(segment)
    return indices


def _balanced_line_indices(block, max_line_chars):
    """Assign words to stable, balanced caption lines within the budget.

    The signature sweep needs to know exactly which line is currently being
    spoken. Relying on libass auto-wrap would make that renderer-dependent, so
    we choose and emit the line breaks ourselves. ``max_line_chars`` comes from
    _signature_line_budget.

    Two lines cover almost every block, but word boundaries can conspire — a
    35-character block of "kompliziert zusammenarbeit wirklich" has no two-way
    split that fits. Forcing two lines there is what produced captions wider
    than the frame, so we use as few lines as the budget allows and then even
    them out.
    """
    if len(block) <= 1:
        return [0] * len(block)

    words = [str(word['word']) for word in block]
    indices = _wrap_line_indices(words, max_line_chars, max_line_chars)
    line_count = max(indices) + 1
    if line_count <= 1:
        return indices

    # Balance: the tightest limit that still needs the same number of lines
    # turns "full / full / leftover" into evenly filled lines.
    balanced = indices
    for limit in range(max_line_chars - 1, 0, -1):
        candidate = _wrap_line_indices(words, limit, max_line_chars)
        if max(candidate) + 1 != line_count:
            break
        balanced = candidate
    return balanced


def _join_ass_words(block, line_indices, max_line_chars,
                    word_prefixes=None, uppercase=True, segments=None):
    """Serialize a block with explicit line breaks and optional per-word tags.

    ``segments`` (portrait) splits a word by width instead of by
    ``max_line_chars``.
    """
    rendered = []
    previous_line = line_indices[0] if line_indices else 0
    for index, word in enumerate(block):
        if index:
            rendered.append(r"\N" if line_indices[index] != previous_line else " ")
        text = str(word['word'])
        if uppercase:
            text = text.upper()
        parts = segments(text) if segments else _word_display_segments(text, max_line_chars)
        text = r"\N".join(_escape_ass_text(part) for part in parts)
        if word_prefixes is not None:
            rendered.append(word_prefixes[index])
        rendered.append(text)
        previous_line = line_indices[index]
    return "".join(rendered)


def _signature_block_layout(block, line_budget, portrait):
    """Lines, word splitting and block scale of one signature block.

    Legacy: the character budget, no scale. Portrait: real widths, and the
    whole block shrinks before any word is split.
    """
    if portrait is None:
        return _balanced_line_indices(block, line_budget), None, 1.0
    layout = portrait[1]
    texts = [layout.display(word['word']) for word in block]
    scale = layout.scale_for(texts)
    return (
        layout.balanced_line_indices(texts, scale),
        lambda text: layout.segments(text, scale),
        scale,
    )


def _signature_scale_tags(scale_x, scale):
    """The preset's \\fscx, shrunk together with \\fscy by a block scale."""
    if scale >= 1.0:
        return f"\\fscx{scale_x}"
    return f"\\fscx{_scale_percent(scale, scale_x)}\\fscy{_scale_percent(scale)}"


def _neon_visible_prefix(color, fill_alpha="00", outline_alpha="00", outline_color=None):
    ass_color = _hex_to_ass_inline_color(color)
    ass_outline = _hex_to_ass_inline_color(outline_color) if outline_color else ass_color
    return (
        f"{{\\alpha&H00&\\1a&H{fill_alpha}&\\3a&H{outline_alpha}&"
        f"\\c{ass_color}\\3c{ass_outline}}}"
    )


def _generate_neon_sweep_ass(blocks, output_path, alignment, fontsize, font_name,
                             placement=None):
    """Render cumulative, line-aware neon karaoke with CapCut's four-stage glow."""
    line_budget = _signature_line_budget(
        _signature_final_fontsize(fontsize), _NEON_SWEEP_SCALE_X,
    )
    portrait = _signature_portrait(
        placement, font_name, fontsize, _NEON_SWEEP_SCALE_X, SIGNATURE_PLAY_RES_X,
        _SIGNATURE_INK, _SIGNATURE_BLUR,
    )
    header = _signature_ass_header(
        font_name, fontsize, alignment, geometry=portrait[0] if portrait else None,
    )
    events = []

    for block_index, block in enumerate(blocks):
        if not block:
            continue
        style = _block_style(placement, block, "Signature", portrait[1] if portrait else None)
        boundaries = _quantized_block_boundaries(block)
        line_indices, segments, scale = _signature_block_layout(block, line_budget, portrait)
        scale_tags = _signature_scale_tags(_NEON_SWEEP_SCALE_X, scale)
        color = _NEON_SWEEP_PALETTE[block_index % len(_NEON_SWEEP_PALETTE)]
        for active_index, _word in enumerate(block):
            start_cs = boundaries[active_index]
            end_cs = boundaries[active_index + 1]
            if end_cs <= start_cs:
                continue

            active_line = line_indices[active_index]
            active_mask = [
                line_indices[index] == active_line and index <= active_index
                for index in range(len(block))
            ]
            start = _format_ass_centiseconds(start_cs)
            end = _format_ass_centiseconds(end_cs)

            # CapCut replaces the white words with the active colour.  Rendering
            # the colour over a permanent white copy makes cyan/green/red look
            # washed out, so every interval receives a complementary white mask
            # and a coloured mask.
            #
            # Stacking order matters: the two masks are interleaved so that a
            # wide coloured bloom can never cover the crisp white core of a
            # neighbouring word. Widest blur ends up at the bottom, the two
            # sharp cores on top.
            for glow_index, (border, blur, fill_alpha, outline_alpha) in enumerate(
                _NEON_SWEEP_GLOW_LAYERS
            ):
                white_layer = 2 * glow_index
                color_layer = white_layer + 1

                if glow_index in _NEON_SWEEP_WHITE_GLOW_INDICES:
                    white_prefixes = [
                        "{\\alpha&HFF&}"
                        if is_active else
                        _neon_visible_prefix("FFFFFF", fill_alpha, outline_alpha)
                        for is_active in active_mask
                    ]
                    white_text = _join_ass_words(
                        block, line_indices, line_budget,
                        word_prefixes=white_prefixes, uppercase=True, segments=segments,
                    )
                    events.append(
                        f"Dialogue: {white_layer},{start},{end},{style},,0,0,0,,"
                        f"{{{scale_tags}\\bord{border}\\blur{blur}}}"
                        f"{white_text}"
                    )

                color_prefixes = [
                    _neon_visible_prefix(color, fill_alpha, outline_alpha)
                    if is_active else "{\\alpha&HFF&}"
                    for is_active in active_mask
                ]
                colored_text = _join_ass_words(
                    block, line_indices, line_budget,
                    word_prefixes=color_prefixes, uppercase=True, segments=segments,
                )
                events.append(
                    f"Dialogue: {color_layer},{start},{end},{style},,0,0,0,,"
                    f"{{{scale_tags}\\bord{border}\\blur{blur}}}"
                    f"{colored_text}"
                )

    return _write_ass_file(output_path, header, events)


def probe_frame_size(video_path):
    """Displayed (width, height) of the first video stream, or None.

    FFmpeg auto-rotates before the ass filter runs, so a 90/270 degree display
    matrix swaps the stored size.
    """
    try:
        output = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0",
             video_path],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        width, height = (int(value) for value in output.strip().splitlines()[0].split("x")[:2])
    except Exception:
        return None
    if width <= 0 or height <= 0:
        return None
    if video_encoding.source_rotation(video_path) in (90, 270):
        width, height = height, width
    return width, height


def _valid_frame_size(frame_size):
    try:
        width, height = (int(value) for value in frame_size)
    except (TypeError, ValueError):
        return None
    return (width, height) if width > 0 and height > 0 else None


def _signature_play_res_x(frame_size):
    """Script width that matches the frame aspect at PlayResY 288.

    On a 16:9 frame the 162 px vertical canvas scales \\bord 23.7x sideways but
    only 7.5x vertically, which smears a dark contour into a horizontal
    smudge. Matching the aspect (512 for 16:9) keeps outlines round. Never go
    below 162: the line budget is computed on that width.
    """
    size = _valid_frame_size(frame_size)
    if not size:
        return SIGNATURE_PLAY_RES_X
    width, height = size
    return max(SIGNATURE_PLAY_RES_X, round(SIGNATURE_PLAY_RES_Y * width / height))


def _scaled_blur(blur, frame_size):
    size = _valid_frame_size(frame_size)
    height = size[1] if size else _NEON_TUBE_BLUR_REFERENCE_HEIGHT
    value = blur * height / _NEON_TUBE_BLUR_REFERENCE_HEIGHT
    return f"{value:.2f}".rstrip("0").rstrip(".") or "0"


def _mix_with_white(hex_color, amount):
    return "".join(
        f"{round(channel + (255 - channel) * amount):02X}"
        for channel in (int(hex_color[index:index + 2], 16) for index in (0, 2, 4))
    )


def _generate_neon_tube_ass(blocks, output_path, alignment, fontsize, font_name,
                            frame_size=None, placement=None):
    """Neon Sweep's cumulative line reveal, drawn as crisp neon tubes."""
    play_res_x = _signature_play_res_x(frame_size)
    # Same wrapping as Neon Sweep on every frame shape: the budget stays on
    # the 162 px vertical canvas even when the script canvas is wider. A
    # portrait placement measures the line between its own side margins.
    line_budget = _signature_line_budget(
        _signature_final_fontsize(fontsize), _NEON_TUBE_SCALE_X,
    )
    portrait = _signature_portrait(
        placement, font_name, fontsize, _NEON_TUBE_SCALE_X, play_res_x,
        _NEON_TUBE_INK, float(_scaled_blur(_NEON_TUBE_BLUR, frame_size)),
    )
    header = _signature_ass_header(
        font_name, fontsize, alignment, play_res_x=play_res_x,
        geometry=portrait[0] if portrait else None,
    )
    layers = [
        (words, border, _scaled_blur(blur, frame_size), fill, outline, fill_alpha, outline_alpha)
        for words, border, blur, fill, outline, fill_alpha, outline_alpha in _NEON_TUBE_LAYERS
    ]
    events = []

    for block_index, block in enumerate(blocks):
        if not block:
            continue
        style = _block_style(placement, block, "Signature", portrait[1] if portrait else None)
        boundaries = _quantized_block_boundaries(block)
        line_indices, segments, scale = _signature_block_layout(block, line_budget, portrait)
        scale_tags = _signature_scale_tags(_NEON_TUBE_SCALE_X, scale)
        colour = _NEON_SWEEP_PALETTE[block_index % len(_NEON_SWEEP_PALETTE)]
        tint = _mix_with_white(colour, _NEON_TUBE_CORE_WHITE)
        for active_index, _word in enumerate(block):
            start_cs = boundaries[active_index]
            end_cs = boundaries[active_index + 1]
            if end_cs <= start_cs:
                continue

            active_line = line_indices[active_index]
            spoken_mask = [
                line_indices[index] == active_line and index <= active_index
                for index in range(len(block))
            ]
            start = _format_ass_centiseconds(start_cs)
            end = _format_ass_centiseconds(end_cs)

            for layer, (words, border, blur, fill, outline, fill_alpha, outline_alpha) in enumerate(layers):
                visible = _neon_visible_prefix(
                    {"colour": colour, "tint": tint}.get(fill, fill),
                    fill_alpha, outline_alpha,
                    outline_color=colour if outline == "colour" else outline,
                )
                prefixes = [
                    visible
                    if words == "all" or (words == "spoken") == is_spoken
                    else "{\\alpha&HFF&}"
                    for is_spoken in spoken_mask
                ]
                text = _join_ass_words(
                    block, line_indices, line_budget,
                    word_prefixes=prefixes, uppercase=True, segments=segments,
                )
                events.append(
                    f"Dialogue: {layer},{start},{end},{style},,0,0,0,,"
                    f"{{{scale_tags}\\bord{border}\\blur{blur}}}{text}"
                )

    return _write_ass_file(output_path, header, events)


def _hsv_hex(hue, saturation=1.0, value=1.0):
    red, green, blue = colorsys.hsv_to_rgb((hue % 360.0) / 360.0, saturation, value)
    return f"{round(red * 255):02X}{round(green * 255):02X}{round(blue * 255):02X}"


def _rainbow_word_text(word, start_hue, end_hue, duration_ms,
                       saturation, fill_alpha, outline_alpha, max_line_chars,
                       split_word=None):
    """Animate CapCut's spectrum plus its white light sweep across a word.

    ``split_word`` (portrait) splits by width instead of by ``max_line_chars``.
    """
    text = str(word).upper()
    segments = split_word(text) if split_word else _word_display_segments(text, max_line_chars)
    character_count = max(1, sum(len(segment) for segment in segments))

    def character_color(hue, character_fraction, time_fraction):
        # The original has a subtle hue slope across the word and a much
        # brighter, low-saturation band that travels right-to-left.  A narrow
        # Gaussian avoids the hard per-letter colour jumps of a basic rainbow.
        local_hue = hue + (character_fraction - 0.5) * 24.0
        shine_center = 1.05 - 1.10 * time_fraction
        shine_distance = abs(character_fraction - shine_center)
        shine = math.exp(-((shine_distance / 0.22) ** 2))
        local_saturation = saturation * (1.0 - 0.94 * shine)
        return _hex_to_ass_inline_color(
            _hsv_hex(local_hue, saturation=local_saturation)
        )

    # The source preview is 43 frames at 40 ms per frame.  Keep each hue
    # waypoint at most about one source frame apart so RGB interpolation never
    # reveals the six visible colour jumps of the previous implementation.
    transition_steps = max(7, min(16, math.ceil(duration_ms / 45)))
    rendered = [f"{{\\1a&H{fill_alpha}&\\3a&H{outline_alpha}&}}"]
    character_index = 0
    for segment_index, segment in enumerate(segments):
        if segment_index:
            rendered.append(r"\N")
        for character in segment:
            character_fraction = (character_index + 0.5) / character_count
            start_color = character_color(start_hue, character_fraction, 0.0)
            transforms = []
            for step in range(1, transition_steps + 1):
                fraction = step / transition_steps
                segment_start = round(duration_ms * (step - 1) / transition_steps)
                segment_end = round(duration_ms * fraction)
                step_color = character_color(
                    start_hue + (end_hue - start_hue) * fraction,
                    character_fraction,
                    fraction,
                )
                transforms.append(
                    f"\\t({segment_start},{segment_end},"
                    f"\\c{step_color}\\3c{step_color})"
                )
            rendered.append(
                f"{{\\c{start_color}\\3c{start_color}{''.join(transforms)}}}"
                f"{_escape_ass_text(character)}"
            )
            character_index += 1
    return "".join(rendered)


def _generate_rainbow_word_ass(blocks, output_path, alignment, fontsize, font_name,
                               placement=None):
    """Render one current word with the measured 1.72 s CapCut spectrum flow."""
    line_budget = _signature_line_budget(
        _signature_final_fontsize(fontsize), _RAINBOW_SCALE_X,
    )
    portrait = _signature_portrait(
        placement, font_name, fontsize, _RAINBOW_SCALE_X, SIGNATURE_PLAY_RES_X,
        _SIGNATURE_INK, _SIGNATURE_BLUR,
    )
    header = _signature_ass_header(
        font_name, fontsize, alignment, geometry=portrait[0] if portrait else None,
    )
    events = []

    for block_index, block in enumerate(blocks):
        if not block:
            continue
        style = _block_style(placement, block, "Signature", portrait[1] if portrait else None)
        _lines, split_word, scale = _signature_block_layout(block, line_budget, portrait)
        scale_tags = _signature_scale_tags(_RAINBOW_SCALE_X, scale)
        boundaries = _quantized_block_boundaries(block)
        block_duration = max(1, boundaries[-1] - boundaries[0])
        hue_origin = (350.0 + block_index * 47.0) % 360.0

        for word_index, word in enumerate(block):
            start_cs = boundaries[word_index]
            end_cs = boundaries[word_index + 1]
            if end_cs <= start_cs:
                continue

            # The WebP uses a one-frame crossfade where the outgoing and next
            # word briefly overlap.  Two centiseconds on either side plus a
            # 40 ms fade recreates that transition without a black flash.
            display_start_cs = max(boundaries[0], start_cs - 2)
            display_end_cs = min(boundaries[-1], end_cs + 2)
            start_fraction = (display_start_cs - boundaries[0]) / block_duration
            end_fraction = (display_end_cs - boundaries[0]) / block_duration
            start_hue = hue_origin + 300.0 * start_fraction
            end_hue = hue_origin + 300.0 * end_fraction
            duration_ms = max(10, (display_end_cs - display_start_cs) * 10)
            fade_ms = min(40, max(10, duration_ms // 4))
            start = _format_ass_centiseconds(display_start_cs)
            end = _format_ass_centiseconds(display_end_cs)

            for layer, ((border, blur, fill_alpha, outline_alpha), saturation) in enumerate(
                zip(_SIGNATURE_GLOW_LAYERS, _RAINBOW_GLOW_SATURATIONS)
            ):
                colored_word = _rainbow_word_text(
                    word['word'], start_hue, end_hue, duration_ms,
                    saturation, fill_alpha, outline_alpha, line_budget,
                    split_word=split_word,
                )
                events.append(
                    f"Dialogue: {layer},{start},{end},{style},,0,0,0,,"
                    f"{{{scale_tags}\\bord{border}\\blur{blur}"
                    f"\\fad({fade_ms},{fade_ms})}}{colored_word}"
                )

    return _write_ass_file(output_path, header, events)


def generate_ass(transcript, clip_start, clip_end, output_path,
                 max_chars=20, max_duration=2.0, alignment='bottom',
                 fontsize=16, font_name="Verdana", font_color="#FFFFFF",
                 border_color="#000000", border_width=2,
                 highlight_color="#FFD700", bg_color="#000000", bg_opacity=0.0,
                 effect="none", base_opacity=1.0, uppercase=False,
                 preset="custom", frame_size=None, placement=None):
    """
    Generates a karaoke-style ASS file: each block is shown like the SRT path,
    but the currently spoken word is rendered in highlight_color (modern
    TikTok/CapCut caption look). One dialogue event per word, back to back, so
    the highlight moves with the audio without flicker.

    effect: "none" | "glow" (neon shine around the active word) |
            "pop" (active word scales up) | "box" (thick colored outline) |
            "bounce" (subtle spring: overshoot past target, settle back).
    base_opacity: opacity of the non-active words — dimmed base text is the
    modern captioneer look (e.g. 0.4).
    frame_size: (width, height) of the video the file gets burned into. Only
    Neon Tube uses it, to keep its contour round and its glow the same size
    on every resolution; without it the preset assumes 1080x1920.
    placement: a caption_placement.CaptionPlacement for a portrait frame.
    Every block then sits in one slot inside the safe zone and ``alignment``
    is ignored. None keeps the legacy output byte for byte.
    """
    preset = str(preset or "custom").lower()
    if placement is not None and frame_size is None:
        frame_size = placement.frame_size
    portrait = None
    if preset == "neon_tube":
        # Same wrapping as Neon Sweep (identical font scaling and budget).
        max_chars = 2 * _signature_line_budget(
            _signature_final_fontsize(fontsize), _NEON_TUBE_SCALE_X,
        )
        max_duration = max(max_duration, 2.6)
        portrait = _signature_portrait(
            placement, font_name, fontsize, _NEON_TUBE_SCALE_X, _signature_play_res_x(frame_size),
            _NEON_TUBE_INK, float(_scaled_blur(_NEON_TUBE_BLUR, frame_size)),
        )
    elif preset == "neon_sweep":
        # Keep a block down to roughly two budgeted lines. How much actually
        # fits depends on the font size the user picked, so deriving it is the
        # point: the previous fixed 34 characters produced 20-character lines
        # that ran off both edges of a 1080px frame at the preset's own default
        # size. Word boundaries can still force a third line, which the wrapper
        # handles rather than overflowing.
        max_chars = 2 * _signature_line_budget(
            _signature_final_fontsize(fontsize), _NEON_SWEEP_SCALE_X,
        )
        max_duration = max(max_duration, 2.6)
        portrait = _signature_portrait(
            placement, font_name, fontsize, _NEON_SWEEP_SCALE_X, SIGNATURE_PLAY_RES_X,
            _SIGNATURE_INK, _SIGNATURE_BLUR,
        )
    elif preset == "rainbow_word":
        # Rainbow Word shows a single word, so the budget only has to stop one
        # word from overflowing; long words are split across visual segments.
        max_chars = 2 * _signature_line_budget(
            _signature_final_fontsize(fontsize), _RAINBOW_SCALE_X,
        )
        max_duration = max(max_duration, 2.4)
        portrait = _signature_portrait(
            placement, font_name, fontsize, _RAINBOW_SCALE_X, SIGNATURE_PLAY_RES_X,
            _SIGNATURE_INK, _SIGNATURE_BLUR,
        )
    elif placement is not None:
        portrait = _caption_portrait(
            placement, font_name, fontsize, border_width, bg_opacity, effect, uppercase,
        )

    fits = None
    if portrait is not None:
        # Portrait blocks are built from real line widths, two lines at most.
        fits = portrait[1].fits
        if preset in ("neon_tube", "neon_sweep", "rainbow_word"):
            max_chars = math.inf
    blocks = _collect_word_blocks(
        transcript, clip_start, clip_end, max_chars, max_duration, fits=fits,
    )
    if not blocks:
        return False

    if preset == "neon_tube":
        return _generate_neon_tube_ass(
            blocks, output_path, alignment, fontsize, font_name, frame_size=frame_size,
            placement=placement,
        )
    if preset == "neon_sweep":
        return _generate_neon_sweep_ass(
            blocks, output_path, alignment, fontsize, font_name, placement=placement,
        )
    if preset == "rainbow_word":
        return _generate_rainbow_word_ass(
            blocks, output_path, alignment, fontsize, font_name, placement=placement,
        )

    # Match the SRT burn path: PlayResY 288 keeps font sizes consistent.
    final_fontsize = int(_clamp_number(fontsize, 10, 200, 16) * 0.85)
    if final_fontsize < 10:
        final_fontsize = 10

    align_map = {'top': 8, 'middle': 5, 'bottom': 2}
    ass_alignment = align_map.get(str(alignment).lower(), 2)

    safe_font = _sanitize_font_name(font_name)
    base_opacity = _clamp_number(base_opacity, 0.05, 1.0, 1.0)
    # Dim inactive words via a fully-opaque scaled color (NOT alpha — see
    # _dim_hex_color); the active word overrides the color inline.
    primary_colour = hex_to_ass_color(_dim_hex_color(font_color, base_opacity), 1.0)
    bg_opacity = _clamp_number(bg_opacity, 0.0, 1.0, 0.0)
    border_width = _clamp_number(border_width, 0, 10, 2)

    if bg_opacity > 0:
        border_style = 3
        outline_colour = hex_to_ass_color(bg_color, bg_opacity, fallback="000000")
        outline_width = 1
    else:
        border_style = 1
        outline_colour = hex_to_ass_color(border_color, 1.0, fallback="000000")
        outline_width = max(1, int(border_width))

    back_colour = hex_to_ass_color("#000000", 0.0)
    highlight_inline = _hex_to_ass_inline_color(highlight_color, fallback="FFD700")

    # Inline override tags for the active word; {\r} after it resets to the
    # (dimmed) style so the rest of the block stays untouched. Scale effects
    # are duration-aware: restarting a 180 ms spring on a 20 ms word caused
    # the visible micro-strobe reported for Bounce subtitles.
    def active_prefix_for(duration_ms, scale=1.0):
        # Pop and Bounce set \fscx/\fscy absolutely, so a shrunken block
        # (portrait) scales their values too.
        size = lambda value: _scale_percent(scale, value)
        if effect == "glow":
            glow_bord = max(3, int(outline_width) + 2)
            return (f"{{\\c&HFFFFFF&\\3c{highlight_inline}"
                    f"\\bord{glow_bord}\\blur{_KARAOKE_GLOW_BLUR}}}")
        if effect == "box":
            box_bord = max(4, int(outline_width) + 3)
            return (f"{{\\c&HFFFFFF&\\3c{highlight_inline}"
                    f"\\bord{box_bord}\\blur0}}")
        if effect == "pop" and duration_ms >= 120:
            return (f"{{\\c{highlight_inline}"
                    f"\\fscx{size(75)}\\fscy{size(75)}"
                    f"\\t(0,120,\\fscx{size(112)}\\fscy{size(112)})}}")
        if effect == "bounce" and duration_ms >= 180:
            return (f"{{\\c{highlight_inline}"
                    f"\\fscx{size(85)}\\fscy{size(85)}"
                    f"\\t(0,90,\\fscx{size(108)}\\fscy{size(108)})"
                    f"\\t(90,180,\\fscx{size(100)}\\fscy{size(100)})}}")
        return f"{{\\c{highlight_inline}}}"

    style_body = (
        f"{safe_font},{final_fontsize},{primary_colour},{primary_colour},"
        f"{outline_colour},{back_colour},1,0,0,0,100,100,0,0,{border_style},"
        f"{outline_width},0"
    )
    layout = None
    if portrait is None:
        play_res = "PlayResY: 288\n"
        styles = f"Style: Default,{style_body},{ass_alignment},10,10,25,1\n"
    else:
        # The canvas libass assumes for PlayResY 288 without PlayResX, now
        # written out because the margins are measured on it.
        geometry, layout = portrait
        play_res = f"PlayResX: {CAPTION_PLAY_RES_X}\nPlayResY: {CAPTION_PLAY_RES_Y}\n"
        styles = _slot_style_lines(style_body, geometry)

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"{play_res}"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"{styles}"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events = []
    for block in blocks:
        style = _block_style(placement, block, "Default", layout)
        # Portrait: a word too wide for the line shrinks the whole block.
        # {\r} resets to the style, so the reset carries the scale again.
        scale = layout.block_scale(block) if layout else 1.0
        line_prefix, reset = "", "{\\r}"
        if scale < 1.0:
            line_prefix = f"{{\\fscx{_scale_percent(scale)}\\fscy{_scale_percent(scale)}}}"
            reset = f"{{\\r\\fscx{_scale_percent(scale)}\\fscy{_scale_percent(scale)}}}"
        # Quantize each boundary once. Adjacent events therefore share the
        # exact same integer tick and can never overlap after formatting.
        boundaries = [_ass_centiseconds(block[0]['start'])]
        boundaries.extend(_ass_centiseconds(word['start']) for word in block[1:])
        boundaries.append(_ass_centiseconds(block[-1]['end']))
        for boundary_index in range(1, len(boundaries)):
            boundaries[boundary_index] = max(boundaries[boundary_index], boundaries[boundary_index - 1])

        for i, word in enumerate(block):
            start_cs = boundaries[i]
            end_cs = boundaries[i + 1]
            if end_cs <= start_cs:
                continue
            active_prefix = active_prefix_for((end_cs - start_cs) * 10, scale)

            parts = []
            for j, other in enumerate(block):
                text = _escape_ass_text(other['word'])
                if uppercase:
                    text = text.upper()
                if layout:
                    text = r"\N".join(layout.segments(text, scale))
                if j == i:
                    parts.append(f"{active_prefix}{text}{reset}")
                else:
                    parts.append(text)

            events.append(
                f"Dialogue: 0,{_format_ass_centiseconds(start_cs)},"
                f"{_format_ass_centiseconds(end_cs)},{style},,0,0,0,,{line_prefix}{' '.join(parts)}"
            )

    if not events:
        return False

    with open(output_path, 'w', encoding='utf-8-sig') as f:
        f.write(header + "\n".join(events) + "\n")

    return True


# Classic and Karaoke share libass' default canvas: PlayResY 288 and, without
# an explicit PlayResX, 384. FFmpeg's SRT decoder writes the same 384x288.
CAPTION_PLAY_RES_X = 384
CAPTION_PLAY_RES_Y = 288


def _caption_portrait(placement, font_name, fontsize, border_width, bg_opacity,
                      effect="none", uppercase=False):
    """Slot geometry and layout of Classic or Karaoke on a portrait frame.

    The margins hold the outline (or box), plus the wider outline and blur of
    the Glow and Box effects. Pop and Bounce widen the active word for a
    moment, so the layout measures every word at that peak.
    """
    style = _classic_style(fontsize, font_name, "#FFFFFF", "#000000", border_width,
                           "#000000", bg_opacity)
    outline_width = style["outline_width"]
    ink = outline_width
    if effect == "glow":
        ink = max(ink, max(3, int(outline_width) + 2))
    elif effect == "box":
        ink = max(ink, max(4, int(outline_width) + 3))
    geometry = caption_placement.slot_geometry(
        placement.safe_zone, CAPTION_PLAY_RES_X, CAPTION_PLAY_RES_Y, ink,
        blur_px=_KARAOKE_GLOW_BLUR if effect == "glow" else 0,
        frame_size=placement.frame_size,
    )
    layout = _PortraitLayout(
        style["font_name"], style["fontsize"],
        caption_placement.usable_width(geometry, CAPTION_PLAY_RES_X),
        caption_placement.glyph_scale_x(placement.frame_size, CAPTION_PLAY_RES_X, CAPTION_PLAY_RES_Y),
        peak={"pop": 1.12, "bounce": 1.08}.get(effect, 1.0), uppercase=uppercase,
        band_height=_band_height(geometry, placement.safe_zone, style["fontsize"], CAPTION_PLAY_RES_Y),
    )
    return geometry, layout


def generate_classic_ass(transcript, clip_start, clip_end, output_path,
                         max_chars=20, max_duration=2.0, placement=None,
                         alignment="bottom", fontsize=16, font_name="Verdana",
                         font_color="#FFFFFF", border_color="#000000", border_width=2,
                         bg_color="#000000", bg_opacity=0.0):
    """Classic captions as ASS, for portrait frames.

    SRT holds one alignment and one set of margins per file, so it cannot put
    one block on the seam and the next at the bottom. This writes the same
    blocks as generate_srt with the same look the SRT burn gets from
    build_subtitle_filter (font, size, colours, outline or box) on the same
    384x288 canvas FFmpeg's SRT decoder uses.

    With ``placement`` every block gets one slot inside the safe zone. Without
    it the file reproduces the legacy SRT burn (``alignment``, MarginV 25),
    which is what the equivalence test compares against.
    """
    portrait = None
    if placement is not None:
        portrait = _caption_portrait(placement, font_name, fontsize, border_width, bg_opacity)
    blocks = _collect_word_blocks(
        transcript, clip_start, clip_end, max_chars, max_duration,
        fits=portrait[1].fits if portrait else None,
    )
    if not blocks:
        return False

    style = _classic_style(
        fontsize, font_name, font_color, border_color, border_width, bg_color, bg_opacity,
    )
    style_body = (
        f"{style['font_name']},{style['fontsize']},{style['primary_colour']},&H00FFFFFF,"
        f"{style['outline_colour']},{style['back_colour']},1,0,0,0,100,100,0,0,"
        f"{style['border_style']},{style['outline_width']},0"
    )
    layout = None
    if portrait is None:
        align_map = {'top': 8, 'middle': 5, 'bottom': 2}
        ass_alignment = align_map.get(str(alignment).lower(), 2)
        styles = f"Style: Default,{style_body},{ass_alignment},10,10,25,1\n"
    else:
        geometry, layout = portrait
        styles = _slot_style_lines(style_body, geometry)

    # Script Info mirrors the header FFmpeg generates for an SRT input.
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {CAPTION_PLAY_RES_X}\n"
        f"PlayResY: {CAPTION_PLAY_RES_Y}\n"
        "ScaledBorderAndShadow: yes\n"
        "YCbCr Matrix: None\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"{styles}"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events = []
    for block in blocks:
        start_cs, end_cs = _ass_centiseconds(block[0]['start']), _ass_centiseconds(block[-1]['end'])
        if end_cs <= start_cs:
            continue
        scale = layout.block_scale(block) if layout else 1.0
        words = []
        for word in block:
            text = _escape_ass_text(word['word'])
            if layout:
                text = r"\N".join(layout.segments(text, scale))
            words.append(text)
        prefix = ""
        if scale < 1.0:
            prefix = f"{{\\fscx{_scale_percent(scale)}\\fscy{_scale_percent(scale)}}}"
        events.append(
            f"Dialogue: 0,{_format_ass_centiseconds(start_cs)},{_format_ass_centiseconds(end_cs)},"
            f"{_block_style(placement, block, 'Default', layout)},,0,0,0,,{prefix}{' '.join(words)}"
        )
    return _write_ass_file(output_path, header, events)


def format_srt_block(index, start, end, text):
    def format_time(seconds):
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        millis = int((seconds - int(seconds)) * 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
        
    return f"{index}\n{format_time(start)} --> {format_time(end)}\n{text}\n\n"

_HEX_COLOR_RE = re.compile(r'^[0-9A-Fa-f]{6}$')
_FONT_NAME_RE = re.compile(r'[^A-Za-z0-9 _-]')


def hex_to_ass_color(hex_color, opacity=1.0, fallback="FFFFFF"):
    """Convert #RRGGBB to ASS &HAABBGGRR format. opacity: 0.0=transparent, 1.0=opaque.

    Invalid hex (e.g. "#GGGGGG", None, wrong length) falls back to `fallback`
    instead of raising, so a bad color from the client can't 500 the request.
    """
    hex_digits = str(hex_color or "").lstrip('#')
    if not _HEX_COLOR_RE.match(hex_digits):
        hex_digits = fallback
    opacity = _clamp_number(opacity, 0.0, 1.0, 1.0)
    r = int(hex_digits[0:2], 16)
    g = int(hex_digits[2:4], 16)
    b = int(hex_digits[4:6], 16)
    alpha = round((1.0 - opacity) * 255)
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


def _clamp_number(value, lo, hi, default):
    """Coerce value to float and clamp to [lo, hi]; use default if not numeric."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = float(default)
    return max(lo, min(hi, num))


def _sanitize_font_name(name):
    """Strip anything but [A-Za-z0-9 _-] so the font name can't inject extra
    ASS override fields (commas/braces/backslashes) into force_style."""
    cleaned = _FONT_NAME_RE.sub('', str(name or '')).strip()
    return cleaned or "Verdana"


def _classic_style(fontsize, font_name, font_color, border_color, border_width,
                   bg_color, bg_opacity):
    """Font, colours and outline/box of the Classic style.

    Shared by the SRT burn (force_style) and the portrait ASS file, so both
    look the same:
    - Outline mode (bg_opacity=0): Text with colored outline/border
    - Box mode (bg_opacity>0): Text with semi-transparent background box
    """
    # Font size scaling for ASS virtual resolution (PlayResY=288 default)
    # For vertical 1080x1920 video, we need larger text for readability
    final_fontsize = int(_clamp_number(fontsize, 10, 200, 16) * 0.85)
    if final_fontsize < 10:
        final_fontsize = 10

    bg_opacity = _clamp_number(bg_opacity, 0.0, 1.0, 0.0)
    border_width = _clamp_number(border_width, 0, 10, 2)

    if bg_opacity > 0:
        # Box mode: opaque background box
        border_style = 3
        outline_colour = hex_to_ass_color(bg_color, bg_opacity, fallback="000000")
        outline_width = 1
    else:
        # Outline mode: text border/outline
        border_style = 1
        outline_colour = hex_to_ass_color(border_color, 1.0, fallback="000000")
        outline_width = max(1, int(border_width))

    return {
        "font_name": _sanitize_font_name(font_name),
        "fontsize": final_fontsize,
        "primary_colour": hex_to_ass_color(font_color, 1.0),
        "outline_colour": outline_colour,
        "back_colour": hex_to_ass_color("#000000", 0.0),
        "border_style": border_style,
        "outline_width": outline_width,
    }


def build_subtitle_filter(srt_path, alignment=2, fontsize=16,
                          font_name="Verdana", font_color="#FFFFFF",
                          border_color="#000000", border_width=2,
                          bg_color="#000000", bg_opacity=0.0):
    """Build the FFmpeg subtitle filter expression for an SRT or ASS file.
    Supports two modes:
    - Outline mode (bg_opacity=0): Text with colored outline/border
    - Box mode (bg_opacity>0): Text with semi-transparent background box
    """
    # Position mapping (ASS v4.00+ numpad alignment: 8 = top center,
    # 6 would be middle right — keep in sync with generate_ass)
    ass_alignment = 2
    align_lower = str(alignment).lower()
    if align_lower == 'top':
        ass_alignment = 8
    elif align_lower == 'middle':
        ass_alignment = 5
    elif align_lower == 'bottom':
        ass_alignment = 2

    style = _classic_style(
        fontsize, font_name, font_color, border_color, border_width, bg_color, bg_opacity,
    )

    # Path handling for FFmpeg filter syntax
    safe_srt_path = _escape_ffmpeg_filter_value(srt_path)

    style_string = (
        f"Alignment={ass_alignment},"
        f"Fontname={style['font_name']},"
        f"Fontsize={style['fontsize']},"
        f"PrimaryColour={style['primary_colour']},"
        f"OutlineColour={style['outline_colour']},"
        f"BackColour={style['back_colour']},"
        f"BorderStyle={style['border_style']},"
        f"Outline={style['outline_width']},"
        f"Shadow=0,"
        f"MarginV=25,"
        f"Bold=1"
    )

    if str(srt_path).lower().endswith('.ass'):
        # ASS files (karaoke style) carry their own styles; force_style would
        # override the per-word color tags.
        return f"ass='{safe_srt_path}'"
    return f"subtitles='{safe_srt_path}':charenc=UTF-8:force_style='{style_string}'"


# Hook entrance animation: gentle slide-up with ease-out plus a short
# alpha fade-in. Deliberately subtle — fast/large moves read as cheap.
HOOK_ENTRANCE_SECONDS = 0.5
HOOK_ENTRANCE_FADE_SECONDS = 0.35
HOOK_ENTRANCE_SLIDE_PX = 60


def layer_encode_tier(subtitle_filter):
    """Burned text keeps the high-quality master tier; hook-only uses reframe."""
    return video_encoding.MASTER if subtitle_filter else video_encoding.REFRAME


def build_layer_command(video_path, output_path, subtitle_filter=None,
                        hook_png=None, hook_x=0, hook_y=0, hook_entrance=False,
                        video_args=None, studio_origin=None):
    """Build ONE FFmpeg command that burns subtitles and/or a hook overlay in
    a single encode pass — chaining separate encodes would double the wait
    and stack generation loss. hook_entrance animates the hook in (slide-up
    with ease-out + fade) instead of having it pop into existence."""
    if not subtitle_filter and not hook_png and studio_origin is None:
        raise ValueError("At least one layer (subtitles or hook) is required")

    cmd = ['ffmpeg', '-y', '-i', video_path]
    if hook_png and hook_entrance:
        # A PNG is a single frame at t=0. fade=alpha would set that one frame
        # to fully transparent and overlay would then repeat it forever, so
        # the hook never becomes visible. Loop the image into a real stream
        # so the fade has frames to progress on; shortest=1 on the overlay
        # ends the infinite loop with the main video.
        cmd.extend(['-loop', '1', '-i', hook_png])
    elif hook_png:
        cmd.extend(['-i', hook_png])

    if studio_origin is not None:
        cmd.extend(['-f', 'image2pipe', '-framerate', str(studio_captions.FPS),
                    '-c:v', 'png', '-i', 'pipe:0'])
        caption_input = 2 if hook_png else 1
        x, y = studio_origin
        subtitle_filter = f"[{caption_input}:v]overlay={int(x)}:{int(y)}:eof_action=pass:repeatlast=0"

    # libass draws straight into the source's 4:2:0 frame. A yuv444p round
    # trip used to run here. On a 4K60 Neon Sweep burn it changed caption-
    # region VMAF by nothing and chroma PSNR by about 1 dB at 54-55 dB, which
    # is invisible even at 3x zoom, but its two full-frame lanczos
    # conversions became the bottleneck once the encoder got fast (cheaper
    # scaler flags were slower than dropping it and lost more chroma). The
    # accurate flags stay for sources that still need a conversion (10-bit,
    # 4:2:2, full range).
    if subtitle_filter:
        cmd.extend([
            '-sws_flags',
            'lanczos+accurate_rnd+full_chroma_int+full_chroma_inp',
        ])
    subtitle_suffix = ",format=yuv420p" if subtitle_filter else ""

    hook_src = "[1:v]"
    hook_pre = ""
    overlay_opts = ""
    y_value = str(int(hook_y))
    if hook_png and hook_entrance:
        overlay_opts = ":shortest=1"
        # Fade the PNG's alpha in, and ease the y position up into place:
        # y(t) = target + slide * (1 - t/D)^2  -> starts slide px lower,
        # decelerates into the final position (ease-out), then stays put.
        hook_pre = (f"[1:v]format=rgba,fade=t=in:st=0"
                    f":d={HOOK_ENTRANCE_FADE_SECONDS}:alpha=1[hk];")
        hook_src = "[hk]"
        y_value = (f"'{int(hook_y)}+{HOOK_ENTRANCE_SLIDE_PX}"
                   f"*pow(1-min(t/{HOOK_ENTRANCE_SECONDS},1),2)'")

    if subtitle_filter and hook_png:
        cmd.extend([
            '-filter_complex',
            f"{hook_pre}[0:v]{subtitle_filter}[v0];"
            f"[v0]{hook_src}overlay={int(hook_x)}:{y_value}{overlay_opts}[v1];"
            f"[v1]{EVEN_PAD_FILTER}{subtitle_suffix}[vout]",
            '-map', '[vout]', '-map', '0:a?',
        ])
    elif studio_origin is not None:
        cmd.extend([
            '-filter_complex', f"[0:v]{subtitle_filter},{EVEN_PAD_FILTER}{subtitle_suffix}[vout]",
            '-map', '[vout]', '-map', '0:a?',
        ])
    elif hook_png:
        cmd.extend([
            '-filter_complex',
            f"{hook_pre}[0:v]{hook_src}overlay={int(hook_x)}:{y_value}{overlay_opts}[v1];"
            f"[v1]{EVEN_PAD_FILTER}[vout]",
            '-map', '[vout]', '-map', '0:a?',
        ])
    else:
        cmd.extend([
            '-vf',
            f"{subtitle_filter},{EVEN_PAD_FILTER}{subtitle_suffix}",
        ])

    # The approved neon reference was rendered at CRF 18 / slow. Burned text
    # keeps that master tier (or its VMAF-calibrated NVENC equivalent) so the
    # result keeps the same sharp core and clean glow gradients. Hook-only
    # renders retain the faster tier because they do not contain fine edges.
    if video_args is None:
        # Without run_encode there is no GPU fallback, so default to libx264.
        video_args = video_encoding.video_encode_args(layer_encode_tier(subtitle_filter), encoder="x264")

    cmd.extend([
        '-c:a', 'copy', *video_args,
        '-pix_fmt', 'yuv420p',
        '-movflags', '+faststart',
        output_path
    ])
    return cmd


# A fixed 30 min limit failed 4K60 videos longer than ~25 min. The libx264
# fallback needs ~5.5 s per second of 4K60, so allow 10x the duration.
LAYER_BURN_MIN_TIMEOUT_SECONDS = 1800
LAYER_BURN_TIMEOUT_PER_SECOND = 10


def _media_duration_seconds(video_path):
    """Container duration in seconds, or 0.0 when ffprobe cannot tell."""
    try:
        output = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", video_path],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        duration = float(output.strip().splitlines()[0])
    except Exception:
        return 0.0
    return duration if 0 < duration < float("inf") else 0.0


def _layer_burn_timeout(video_path):
    return max(LAYER_BURN_MIN_TIMEOUT_SECONDS,
               math.ceil(_media_duration_seconds(video_path) * LAYER_BURN_TIMEOUT_PER_SECOND))


def burn_layers(video_path, output_path, subtitle_path=None, burn_opts=None,
                hook_png=None, hook_x=0, hook_y=0, hook_entrance=False):
    """Render subtitles and/or a hook overlay onto video_path in one pass."""
    subtitle_filter = None
    studio = str(subtitle_path).endswith(".captions")
    runner = None
    studio_origin = None
    if studio:
        runner, studio_origin = studio_captions.runner(subtitle_path, probe_frame_size(video_path))
    elif subtitle_path:
        subtitle_filter = build_subtitle_filter(subtitle_path, **(burn_opts or {}))

    def _build(attempt):
        cmd = build_layer_command(video_path, output_path,
                                  studio_origin=studio_origin,
                                  subtitle_filter=subtitle_filter,
                                  hook_png=hook_png, hook_x=hook_x, hook_y=hook_y,
                                  hook_entrance=hook_entrance,
                                  video_args=attempt.video_args)
        _log(f"🎬 Burning layers (single pass): {' '.join(cmd)}")
        return cmd

    timeout = _layer_burn_timeout(video_path)
    try:
        result = video_encoding.run_encode(
            _build,
            tier=layer_encode_tier(studio or subtitle_filter),
            runner=runner,
            label="Layer burn",
            output_path=output_path,
            warn=_log,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        # run_encode never retries a timeout. FFmpeg was killed mid-write, so
        # the output is a broken MP4 that must not be served.
        try:
            os.remove(output_path)
        except OSError:
            pass
        _log(f"❌ FFmpeg Layer Burn: timed out after {timeout} s")
        raise Exception(f"FFmpeg layer burn timed out after {timeout} s") from exc
    except subprocess.CalledProcessError as exc:
        stderr_text = (exc.stderr or b"").decode(errors='replace')
        _log(f"❌ FFmpeg Layer Error: {stderr_text}")
        raise Exception(f"FFmpeg failed: {stderr_text}")

    return True
