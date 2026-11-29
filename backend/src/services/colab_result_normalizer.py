"""Local, single home of the Colab chunk-result policy (#290).

The remote worker returns what faster-whisper produced (text plus raw start
and end values). The client checks only identity, input integrity, schema and
size; the pipeline stores that raw response before anything here runs. This
module then decides, in one place:

* integrity  -- what makes a raw response unusable data (``check_raw_payload``),
* time policy -- how raw timestamps become output timestamps (``normalize_rows``),
* content     -- what makes the text itself unusable (``check_size``),
* invariants  -- what every normalized or cached chunk must satisfy
                (``check_normalized``).

Time policy never removes or reorders a phrase. Each change is reported as a
correction with the original and the corrected values (numbers only).
"""

import math

from src.services.colab_inference_worker import MAX_ROWS, MAX_TEXT_BYTES

# Decoded-length tolerance between the planned chunk and the decoder's view of
# it (MP3 frame padding), and for rows already normalized/cached.
TIMESTAMP_SLACK = 0.15
# faster-whisper 1.2.1 decodes zero-padded 30 s windows and never clips the
# last window's timestamp tokens to the audio length. A raw time past the audio
# by up to one window is a decoder artifact; more than that cannot come from
# the decoder and is treated as corrupt data.
WHISPER_WINDOW_SECONDS = 30.0

# Correction kinds, in the order they are applied to one row.
START_NEGATIVE = "start_negative"
START_PAST_AUDIO = "start_past_audio"
START_BEFORE_PREVIOUS = "start_before_previous"
END_BEFORE_START = "end_before_start"
END_PAST_AUDIO = "end_past_audio"
END_BEFORE_PREVIOUS = "end_before_previous"
BLANK_ROW_DROPPED = "blank_row_dropped"
CORRECTION_KINDS = (START_NEGATIVE, START_PAST_AUDIO, START_BEFORE_PREVIOUS, END_BEFORE_START,
                    END_PAST_AUDIO, END_BEFORE_PREVIOUS, BLANK_ROW_DROPPED)


class ResultViolation(ValueError):
    """str(exc) is the bare condition; facts carry finite numbers only."""

    def __init__(self, condition, **facts):
        super().__init__(condition)
        self.facts = {k: v for k, v in facts.items()
                      if type(v) is int or (type(v) is float and math.isfinite(v))}


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def check_duration(duration):
    if not _number(duration) or not 0 < duration <= 301:
        raise ResultViolation("duration_invalid")


# --- integrity -------------------------------------------------------------

def check_raw_payload(payload):
    """Schema and size of a raw worker payload. Times may be null (non-finite
    on the Runtime); judging them is the time policy's job, not this one."""
    if (not isinstance(payload, dict) or set(payload) != {"text", "language", "segments"}
            or not isinstance(payload["text"], str) or not isinstance(payload["segments"], list)):
        raise ResultViolation("payload_schema")
    if len(payload["segments"]) > MAX_ROWS:
        raise ResultViolation("rows_limit")
    if len(payload["text"].encode("utf-8")) > MAX_TEXT_BYTES:
        raise ResultViolation("text_limit")
    for number, row in enumerate(payload["segments"]):
        if not isinstance(row, dict) or set(row) != {"start", "end", "text"} or not isinstance(row["text"], str):
            raise ResultViolation("segment_schema", segment=number)
        if any(row[k] is not None and not _number(row[k]) for k in ("start", "end")):
            raise ResultViolation("segment_schema", segment=number)
    if payload["text"] != "".join(row["text"] for row in payload["segments"]):
        raise ResultViolation("payload_mismatch")


# --- time policy -----------------------------------------------------------

def normalize_rows(segments, duration):
    """Raw rows -> output rows plus corrections. Order and text are kept.

    * null time                      -> ``timestamp_invalid`` (corrupt data)
    * blank text                     -> row dropped (it carries no phrase)
    * start < 0                      -> 0
    * start past the audio, <= window -> the audio end (a zero-length row)
    * start before the previous row   -> the previous start (order kept)
    * end before start                -> start (zero length)
    * end past the audio, <= window   -> the audio end
    * end before the previous end     -> the previous end
    * any time past the audio by more than one window -> ``start/end_beyond_duration``
    Zero-length rows (start == end) are valid output and are kept.
    """
    rows, corrections = [], []
    for number, raw in enumerate(segments):
        start, end, text = raw["start"], raw["end"], raw["text"]
        if start is None or end is None:
            raise ResultViolation("timestamp_invalid", segment=number)
        facts = {"segment": number, "start": round(float(start), 3), "end": round(float(end), 3),
                 "duration": round(float(duration), 3)}
        if not text.strip():
            corrections.append({**facts, "kinds": [BLANK_ROW_DROPPED], "overshoot": 0.0,
                                "corrected_start": facts["start"], "corrected_end": facts["end"]})
            continue
        if start - duration > WHISPER_WINDOW_SECONDS:
            raise ResultViolation("start_beyond_duration", overshoot=round(float(start - duration), 3), **facts)
        if end - duration > WHISPER_WINDOW_SECONDS:
            raise ResultViolation("end_beyond_duration", overshoot=round(float(end - duration), 3), **facts)
        previous = rows[-1] if rows else None
        kinds, s, e = [], float(start), float(end)
        if s < 0:
            s = 0.0
            kinds.append(START_NEGATIVE)
        if s > duration:
            s = float(duration)
            kinds.append(START_PAST_AUDIO)
        if previous and s < previous["start"]:
            s = previous["start"]
            kinds.append(START_BEFORE_PREVIOUS)
        if e < s:
            e = s
            kinds.append(END_BEFORE_START)
        if e > duration:
            e = float(duration)
            kinds.append(END_PAST_AUDIO)
        if previous and e < previous["end"]:
            e = previous["end"]
            kinds.append(END_BEFORE_PREVIOUS)
        if kinds:
            corrections.append({**facts, "kinds": kinds, "overshoot": round(max(0.0, float(max(start, end)) - duration), 3),
                                "corrected_start": round(s, 3), "corrected_end": round(e, 3)})
            rows.append({"start": s, "end": e, "text": text})
        else:
            rows.append({"start": start, "end": end, "text": text})
    return rows, corrections


# --- quality (diagnostic only) ---------------------------------------------

# A phrase decoded past the audio end that, once clipped, covers less real
# audio than the timestamp slack. The zero-padded last Whisper window commonly
# produces such closing phrases (installed run 2026-11-29, chunk 5: "시청해주셔서
# 감사합니다." at 299.98-329.96 s, absent from the Local reference) (#296).
TEXT_BEYOND_AUDIO = "text_beyond_audio"
QUALITY_KINDS = (TEXT_BEYOND_AUDIO,)


def quality_findings(corrections):
    """Rows to review, derived from the time corrections. Diagnostic only: the
    text is never changed, dropped or used to fail a chunk."""
    findings = []
    for item in corrections:
        if ((END_PAST_AUDIO in item["kinds"] or START_PAST_AUDIO in item["kinds"])
                and item["corrected_end"] - item["corrected_start"] < TIMESTAMP_SLACK):
            findings.append({"condition": TEXT_BEYOND_AUDIO, **{k: item[k] for k in (
                "segment", "start", "end", "corrected_start", "corrected_end", "duration", "overshoot")}})
    return findings


# --- content ---------------------------------------------------------------

def repeated_phrase(rows):
    # Require a short, exactly periodic phrase across the result. Length or
    # frequent vocabulary alone is insufficient evidence of a decoding loop.
    text = " ".join(" ".join(row["text"] for row in rows).split())
    for candidate in (text, text + " "):
        period = (candidate + candidate).find(candidate, 1)
        if 0 < period <= 256 and period * 64 <= len(candidate):
            return True
    return False


def check_size(rows, text_bytes, *, complete=False):
    oversized = len(rows) > MAX_ROWS or text_bytes > MAX_TEXT_BYTES
    if (oversized or complete) and text_bytes > 12000 and repeated_phrase(rows):
        raise ResultViolation("repetition_suspected")
    if not oversized:
        return
    raise ResultViolation("rows_limit" if len(rows) > MAX_ROWS else "text_limit")


# --- invariants ------------------------------------------------------------

def check_normalized(start, end, previous, duration, slack=TIMESTAMP_SLACK):
    """Invariant of an output row (live normalized or cached). Returns the end
    bounded by the audio. Never a policy decision: rows reach here normalized."""
    if not _number(start) or not _number(end):
        raise ResultViolation("timestamp_invalid")
    facts = {"start": round(float(start), 3), "end": round(float(end), 3), "duration": round(float(duration), 3)}
    if end < start or (previous and (start < previous["start"] or end < previous["end"])):
        raise ResultViolation("timestamp_reversed", **facts)
    if start < 0 or start > duration:
        raise ResultViolation("interval_invalid", **facts)
    if end > duration + slack:
        raise ResultViolation("end_beyond_duration", overshoot=round(float(end - duration), 3), **facts)
    return min(end, duration)
