"""Single local Colab result policy (#290): integrity, time policy, content, invariants."""

import math

import pytest

from src.services.colab_result_normalizer import (
    TIMESTAMP_SLACK, WHISPER_WINDOW_SECONDS, ResultViolation, check_normalized, check_raw_payload,
    check_size, normalize_rows,
)


def rows(*items):
    return [{"start": a, "end": b, "text": t} for a, b, t in items]


def test_clean_rows_pass_unchanged_without_corrections():
    raw = rows((0.0, 2.5, "가"), (2.5, 2.5, " 나"), (2.5, 300.0, " 다"))
    out, corrections = normalize_rows(raw, 300.0)
    assert out == raw and corrections == []


def test_last_window_overshoot_is_reported_with_before_after_and_amount():
    out, corrections = normalize_rows(rows((280.4, 299.12, "앞"), (299.12, 305.88, " 경계")), 300.0)
    assert [r["text"] for r in out] == ["앞", " 경계"]
    assert out[1] == {"start": 299.12, "end": 300.0, "text": " 경계"}
    assert corrections == [{"segment": 1, "start": 299.12, "end": 305.88, "duration": 300.0,
                            "kinds": ["end_past_audio"], "overshoot": 5.88,
                            "corrected_start": 299.12, "corrected_end": 300.0}]


def test_window_bound_is_inclusive_and_beyond_is_corrupt():
    out, _ = normalize_rows(rows((299.0, 300.0 + WHISPER_WINDOW_SECONDS, "끝")), 300.0)
    assert out[0]["end"] == 300.0
    with pytest.raises(ResultViolation) as error:
        normalize_rows(rows((1.0, 2.0, "앞"), (299.0, 330.5, "끝")), 300.0)
    assert str(error.value) == "end_beyond_duration"
    assert error.value.facts == {"segment": 1, "start": 299.0, "end": 330.5, "duration": 300.0, "overshoot": 30.5}
    with pytest.raises(ResultViolation) as error:
        normalize_rows(rows((331.0, 332.0, "밖")), 300.0)
    assert str(error.value) == "start_beyond_duration" and error.value.facts["segment"] == 0


def test_start_past_audio_within_window_keeps_phrase_as_zero_length_tail():
    out, corrections = normalize_rows(rows((299.0, 300.0, "앞"), (300.4, 301.0, " 뒤")), 300.0)
    assert out[1] == {"start": 300.0, "end": 300.0, "text": " 뒤"}
    assert corrections[0]["kinds"] == ["start_past_audio", "end_past_audio"]


def test_reversed_and_out_of_order_times_keep_text_order():
    out, corrections = normalize_rows(rows((3.0, 5.0, "하나"), (2.0, 1.0, " 둘"), (6.0, 7.0, " 셋")), 10.0)
    assert [r["text"] for r in out] == ["하나", " 둘", " 셋"]
    assert [(r["start"], r["end"]) for r in out] == [(3.0, 5.0), (3.0, 5.0), (6.0, 7.0)]
    assert corrections[0]["kinds"] == ["start_before_previous", "end_before_start", "end_before_previous"]


def test_negative_start_and_blank_rows():
    out, corrections = normalize_rows(rows((-0.2, 1.0, "가"), (1.0, 2.0, "  "), (2.0, 3.0, " 나")), 10.0)
    assert [r["text"] for r in out] == ["가", " 나"] and out[0]["start"] == 0.0
    assert [c["kinds"] for c in corrections] == [["start_negative"], ["blank_row_dropped"]]


def test_null_time_is_corrupt_data():
    with pytest.raises(ResultViolation) as error:
        normalize_rows([{"start": None, "end": 1.0, "text": "가"}], 10.0)
    assert str(error.value) == "timestamp_invalid" and error.value.facts == {"segment": 0}


@pytest.mark.parametrize("payload,condition", [
    ({"text": "가", "language": "ko"}, "payload_schema"),
    ({"text": "가", "language": "ko", "segments": [{"start": 0, "end": "1", "text": "가"}]}, "segment_schema"),
    ({"text": "가", "language": "ko", "segments": [{"start": True, "end": 1, "text": "가"}]}, "segment_schema"),
    ({"text": "가", "language": "ko", "segments": [{"start": 0, "end": 1, "text": "가", "x": 1}]}, "segment_schema"),
    ({"text": "나", "language": "ko", "segments": [{"start": 0, "end": 1, "text": "가"}]}, "payload_mismatch"),
])
def test_raw_payload_integrity(payload, condition):
    with pytest.raises(ResultViolation) as error:
        check_raw_payload(payload)
    assert str(error.value) == condition


def test_raw_payload_accepts_null_times():
    check_raw_payload({"text": "가", "language": "ko", "segments": [{"start": None, "end": None, "text": "가"}]})


def test_repetition_is_a_content_verdict():
    text = "단어 반복 " * 4000
    with pytest.raises(ResultViolation) as error:
        check_size(rows((0.0, 1.0, text)), len(text.encode("utf-8")), complete=True)
    assert str(error.value) == "repetition_suspected"


def test_invariants_accept_zero_length_and_reject_unnormalized_rows():
    assert check_normalized(1.0, 1.0, None, 10.0) == 1.0
    assert check_normalized(9.9, 10.0 + TIMESTAMP_SLACK, None, 10.0) == 10.0
    for start, end, condition in ((2.0, 1.0, "timestamp_reversed"), (10.5, 10.6, "interval_invalid"),
                                  (9.0, 10.2, "end_beyond_duration"), (math.nan, 1.0, "timestamp_invalid")):
        with pytest.raises(ResultViolation) as error:
            check_normalized(start, end, None, 10.0)
        assert str(error.value) == condition


def test_quality_flag_marks_text_left_past_the_audio_without_changing_rows():
    from src.services.colab_result_normalizer import TEXT_BEYOND_AUDIO, quality_findings
    raw = rows((280.0, 299.98, "앞"), (299.98, 329.96, " 시청해주셔서 감사합니다."))
    out, corrections = normalize_rows(raw, 300.0)
    assert [r["text"] for r in out] == ["앞", " 시청해주셔서 감사합니다."]
    findings = quality_findings(corrections)
    assert findings == [{"condition": TEXT_BEYOND_AUDIO, "segment": 1, "start": 299.98, "end": 329.96,
                         "corrected_start": 299.98, "corrected_end": 300.0, "duration": 300.0,
                         "overshoot": 29.96}]
    # A clipped row that still spans real audio, and every other correction kind, are not flagged.
    assert quality_findings(normalize_rows(rows((294.0, 300.02, "긴 문장")), 300.0)[1]) == []
    assert quality_findings(normalize_rows(rows((3.0, 5.0, "a"), (2.0, 1.0, " b")), 10.0)[1]) == []
