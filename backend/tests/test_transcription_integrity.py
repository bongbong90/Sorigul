"""P0 2026-12-12: partial transcriptions must never be DONE.

Two real Local Whisper results stopped at 426.94 s of 3327.242 s (Case A)
and 2075.42 s of 3523.109 s (Case B) with continuous speech afterwards, yet
were committed as DONE and later auto-skipped. These tests pin the shared
integrity contract with
  * exact-scale timelines on a scripted analyzer (Case A/B numbers), and
  * real ffmpeg analysis of short synthetic recordings (speech-like bursts,
    silence, steady hum) -- no lecture audio is stored in the repository.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.domain.models import BundleStatus, FileStatus
from src.domain.transcription import (
    CancellationToken,
    EngineError,
    TranscriptionResult,
    TranscriptionSegment,
)
from src.services import transcription_integrity as integrity
from src.services.job_manager import JobManager
from src.services.output_bundle import OutputBundleWriter
from src.services.scanner import FileScanner
from src.services.transcription_integrity import (
    AudioActivityAnalyzer,
    AudioAnalysisUnavailable,
    BundleIntegrityChecker,
    IntegrityCache,
    IntegrityReport,
    IntegrityStatus,
    TranscriptionIntegrityValidator,
)
from src.services.transcription_runner import TranscriptionRunner

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is required for real audio analysis")
FRAME = integrity.FRAME_SECONDS


# --------------------------------------------------------------------------
# Helpers


def seg(start, end, text="강의 내용"):
    return TranscriptionSegment(start=start, end=end, text=text)


def result_of(segments):
    return TranscriptionResult(text="".join(s.text for s in segments), segments=list(segments))


def speech_segments(start, end, step=5.0):
    out, t = [], start
    while t < end:
        out.append(seg(t, min(end, t + step)))
        t += step
    return out


class ScriptedAudio:
    """Analyzer over a scripted recording: list of (start, end, kind) with
    kind in speech | silence | hum. Levels mimic the real measurements
    (speech bursts around -30 dBFS, room floor -65 dBFS)."""

    def __init__(self, parts, *, fail=False):
        self.parts = parts
        self.fail = fail
        self.calls = []

    @property
    def duration(self):
        return self.parts[-1][1]

    def _level(self, t, frame_index):
        for start, end, kind in self.parts:
            if start <= t < end:
                if kind == "speech":
                    return -28.0 if frame_index % 5 < 3 else -60.0
                if kind == "hum":
                    return -30.0
                return -66.0
        return None

    def levels(self, source, start, duration):
        self.calls.append((start, duration))
        if self.fail:
            raise AudioAnalysisUnavailable("scripted failure")
        end = self.duration if duration is None else min(self.duration, start + duration)
        out, t, i = [], start, 0
        while t < end - 1e-9:
            value = self._level(t, i)
            if value is None:
                break
            out.append(value)
            t += FRAME
            i += 1
        return out


def scripted_validator(parts, *, duration=None, fail=False):
    audio = ScriptedAudio(parts, fail=fail)
    total = audio.duration if duration is None else duration
    return TranscriptionIntegrityValidator(analyzer=audio, duration_probe=lambda _p: total), audio


def write_bundle(mp3: Path, result: TranscriptionResult):
    OutputBundleWriter().commit(mp3, result)


def make_audio(path: Path, parts):
    """Real MP3 from lavfi: speech = 4 Hz bursts of pink noise, silence =
    -70 dB noise floor, hum = steady 120 Hz tone."""
    path.parent.mkdir(parents=True, exist_ok=True)
    inputs, labels = [], []
    for index, (kind, seconds) in enumerate(parts):
        if kind == "speech":
            source = (f"anoisesrc=color=pink:amplitude=0.4:sample_rate=16000:duration={seconds},"
                      "volume=eval=frame:volume='if(lt(mod(t\\,0.25)\\,0.14)\\,1\\,0.02)'")
        elif kind == "hum":
            source = f"sine=frequency=120:sample_rate=16000:duration={seconds},volume=0.3"
        else:
            source = f"anoisesrc=color=white:amplitude=0.0003:sample_rate=16000:duration={seconds}"
        inputs += ["-f", "lavfi", "-i", source]
        labels.append(f"[{index}:a]")
    graph = "".join(labels) + f"concat=n={len(parts)}:v=0:a=1[out]"
    subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-y", *inputs,
         "-filter_complex", graph, "-map", "[out]", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "64k", str(path)],
        check=True, capture_output=True,
    )
    return path


# --------------------------------------------------------------------------
# Exact-scale incident timelines (scripted analyzer)


def test_case_a_427_of_3327_with_speech_after_is_incomplete():
    validator, _ = scripted_validator([(0, 3327.242, "speech")])
    report = validator.evaluate(Path("a.mp3"), speech_segments(0, 426.94))
    assert report.status == IntegrityStatus.INCOMPLETE
    assert report.code == "TRANSCRIPTION_INCOMPLETE"
    assert report.diagnostics["source_duration"] == 3327.242
    assert report.diagnostics["last_segment_end"] == 426.94
    assert report.diagnostics["trailing_gap"] == pytest.approx(2900.302, abs=0.05)
    assert report.diagnostics["segment_coverage"] == pytest.approx(0.1283, abs=0.001)
    message = report.user_message()
    assert "원본 길이 55분 27초" in message and "마지막 전사 7분 07초" in message
    assert "미전사 의심 구간 48분 20초" in message


def test_case_b_2075_of_3523_with_speech_after_is_incomplete():
    validator, _ = scripted_validator([(0, 3523.109, "speech")])
    report = validator.evaluate(Path("b.mp3"), speech_segments(0, 2075.42))
    assert report.status == IntegrityStatus.INCOMPLETE
    assert "원본 길이 58분 43초" in report.user_message()
    assert "마지막 전사 34분 35초" in report.user_message()
    assert "미전사 의심 구간 24분 08초" in report.user_message()


def test_fully_transcribed_long_lecture_is_valid_with_one_tail_decode():
    validator, audio = scripted_validator([(0, 3327.242, "speech")])
    report = validator.evaluate(Path("full.mp3"), speech_segments(0, 3324.42))
    assert report.ok, report.as_dict()
    # Common case cost: one decode of the last seconds, no reference pass.
    assert len(audio.calls) == 1 and audio.calls[0][1] is None


@pytest.mark.parametrize(
    "parts, segments",
    [
        ([(0, 1500, "speech"), (1500, 3300, "silence")], speech_segments(0, 1500)),  # long silence after
        ([(0, 600, "silence"), (600, 2400, "speech")], speech_segments(600, 2400)),  # silence before
        ([(0, 900, "speech"), (900, 1500, "silence"), (1500, 2400, "speech")],
         speech_segments(0, 900) + speech_segments(1500, 2400)),  # long break in the middle
        ([(0, 900, "speech"), (900, 1500, "hum"), (1500, 2400, "speech")],
         speech_segments(0, 900) + speech_segments(1500, 2400)),  # steady hum is not speech
    ],
    ids=["trailing-silence", "leading-silence", "mid-break", "mid-hum"],
)
def test_normal_silence_is_not_a_failure(parts, segments):
    validator, _ = scripted_validator(parts)
    assert validator.evaluate(Path("x.mp3"), segments).ok


def test_missing_speech_in_the_middle_is_incomplete():
    validator, _ = scripted_validator([(0, 2400, "speech")])
    segments = speech_segments(0, 900) + speech_segments(1500, 2400)
    report = validator.evaluate(Path("mid.mp3"), segments)
    assert report.status == IntegrityStatus.INCOMPLETE
    worst = [gap for gap in report.gaps if gap.missing_speech]
    assert [gap.kind for gap in worst] == ["internal"]
    assert "15분 00초~25분 00초" in report.user_message()


def test_missing_speech_at_the_start_is_incomplete():
    validator, _ = scripted_validator([(0, 2400, "speech")])
    report = validator.evaluate(Path("lead.mp3"), speech_segments(300, 2400))
    assert report.status == IntegrityStatus.INCOMPLETE
    assert [gap.kind for gap in report.gaps if gap.missing_speech] == ["leading"]


def test_short_gaps_are_never_judged():
    validator, _ = scripted_validator([(0, 600, "speech")])
    segments = speech_segments(0, 290) + speech_segments(305, 590)  # 15 s gap, 10 s tail
    assert validator.evaluate(Path("short.mp3"), segments).ok


def test_unknown_source_duration_is_never_verified():
    validator = TranscriptionIntegrityValidator(
        analyzer=ScriptedAudio([(0, 10, "speech")], fail=True), duration_probe=lambda _p: None
    )
    report = validator.evaluate(Path("unknown.mp3"), speech_segments(0, 10))
    assert report.status == IntegrityStatus.UNVERIFIABLE
    assert report.code == "INTEGRITY_VERIFICATION_UNAVAILABLE"
    assert not report.ok


def test_unavailable_voice_analysis_with_a_gap_is_never_verified():
    validator, _ = scripted_validator([(0, 3523.109, "speech")], fail=True)
    report = validator.evaluate(Path("b.mp3"), speech_segments(0, 2075.42))
    assert report.status == IntegrityStatus.UNVERIFIABLE and not report.ok


def test_unavailable_voice_analysis_without_any_gap_is_still_unverified():
    # Fail closed: the tail decode is what proves the header is not short.
    validator, _ = scripted_validator([(0, 600, "speech")], fail=True)
    report = validator.evaluate(Path("ok.mp3"), speech_segments(0, 595))
    assert report.status == IntegrityStatus.UNVERIFIABLE and not report.ok
    assert report.diagnostics["voice_analysis"] == "unavailable"


@pytest.mark.parametrize(
    "parts, segments, expected",
    [
        # 30 s clip, 22 s of speech after the last segment: judged and failed.
        ([(0, 30, "speech")], speech_segments(0, 8), IntegrityStatus.INCOMPLETE),
        # 25 s clip, 18 s untranscribed tail: below the 20 s candidate size.
        ([(0, 25, "speech")], speech_segments(0, 7), IntegrityStatus.VALID),
        # 10 minutes of real silence after the lecture (> 120 s, voiced 0 s).
        ([(0, 600, "speech"), (600, 1200, "silence")], speech_segments(0, 600), IntegrityStatus.VALID),
    ],
    ids=["short-clip-missing-speech", "short-clip-below-candidate", "long-silence-over-120s"],
)
def test_short_files_and_long_silence(parts, segments, expected):
    validator, _ = scripted_validator(parts)
    assert validator.evaluate(Path("s.mp3"), segments).status == expected


@pytest.mark.parametrize(
    "segments, detail",
    [
        (speech_segments(0, 600) + [seg(640, 645)], "beyond source"),
        (speech_segments(0, 300) + speech_segments(200, 600, step=7), "overlaps"),
        ([seg(0, 4, "같은 문장"), seg(0, 4, "같은 문장")] + speech_segments(4, 600), "duplicated"),
    ],
    ids=["end-beyond-duration", "overlapping-chunks", "duplicate-segment"],
)
def test_invalid_timeline_is_rejected(segments, detail):
    validator, _ = scripted_validator([(0, 600, "speech")])
    report = validator.evaluate(Path("t.mp3"), segments)
    assert report.status == IntegrityStatus.TIMELINE_INVALID
    assert report.code == "SEGMENT_TIMELINE_INVALID" and detail in report.detail


def test_whisper_tail_overshoot_within_one_window_is_tolerated():
    validator, _ = scripted_validator([(0, 600, "speech")])
    assert validator.evaluate(Path("o.mp3"), speech_segments(0, 600) + [seg(600, 612)]).ok


def test_engine_decoded_length_shortfall_is_incomplete():
    validator, _ = scripted_validator([(0, 3327.242, "speech")])
    report = validator.evaluate(Path("a.mp3"), speech_segments(0, 426.94), engine_decoded_seconds=427.0)
    assert report.status == IntegrityStatus.INCOMPLETE
    assert report.code == "AUDIO_DURATION_MISMATCH"


def test_header_shorter_than_audio_cannot_hide_an_untranscribed_tail():
    # The header claims 430 s, the file really holds 3327 s of speech.
    validator, _ = scripted_validator([(0, 3327.242, "speech")], duration=430.0)
    report = validator.evaluate(Path("a.mp3"), speech_segments(0, 426.94))
    assert report.status == IntegrityStatus.INCOMPLETE
    assert report.diagnostics["decoded_duration"] == pytest.approx(3327.24, abs=0.1)


def test_report_round_trips_for_the_cache():
    validator, _ = scripted_validator([(0, 3327.242, "speech")])
    report = validator.evaluate(Path("a.mp3"), speech_segments(0, 426.94))
    again = IntegrityReport.from_dict(json.loads(json.dumps(report.as_dict())))
    assert again.status == report.status and again.user_message() == report.user_message()


# --------------------------------------------------------------------------
# Real ffmpeg analysis on synthetic recordings


@pytest.fixture(scope="module")
def recordings(tmp_path_factory):
    if FFMPEG is None:
        pytest.skip("ffmpeg is required")
    root = tmp_path_factory.mktemp("integrity-audio")
    return {
        "speech": make_audio(root / "speech.mp3", [("speech", 150)]),
        "tail_silence": make_audio(root / "tail_silence.mp3", [("speech", 60), ("silence", 90)]),
        "lead_silence": make_audio(root / "lead_silence.mp3", [("silence", 60), ("speech", 60)]),
        "mid_break": make_audio(root / "mid_break.mp3", [("speech", 40), ("silence", 60), ("speech", 40)]),
        "mid_hum": make_audio(root / "mid_hum.mp3", [("speech", 40), ("hum", 60), ("speech", 40)]),
        "unicode": make_audio(root / "한글 폴더 🧪" / "민법 1강.mp3", [("speech", 90)]),
    }


@needs_ffmpeg
@pytest.mark.real_integrity
@pytest.mark.parametrize(
    "name, segments, expected",
    [
        ("speech", speech_segments(0, 148), IntegrityStatus.VALID),
        ("speech", speech_segments(0, 40), IntegrityStatus.INCOMPLETE),  # Case A shape
        ("speech", speech_segments(0, 30) + speech_segments(100, 148), IntegrityStatus.INCOMPLETE),
        ("tail_silence", speech_segments(0, 60), IntegrityStatus.VALID),
        ("lead_silence", speech_segments(60, 120), IntegrityStatus.VALID),
        ("mid_break", speech_segments(0, 40) + speech_segments(100, 140), IntegrityStatus.VALID),
        ("mid_hum", speech_segments(0, 40) + speech_segments(100, 140), IntegrityStatus.VALID),
        ("unicode", speech_segments(0, 88), IntegrityStatus.VALID),
        ("unicode", speech_segments(0, 30), IntegrityStatus.INCOMPLETE),
    ],
    ids=["full", "truncated-tail", "missing-middle", "trailing-silence", "leading-silence",
         "mid-break", "mid-hum", "unicode-full", "unicode-truncated"],
)
def test_real_audio_analysis(recordings, name, segments, expected):
    report = TranscriptionIntegrityValidator().evaluate(recordings[name], segments)
    assert report.status == expected, report.as_dict()


@needs_ffmpeg
@pytest.mark.real_integrity
def test_undecodable_source_is_unverifiable(tmp_path):
    fake = tmp_path / "fake.mp3"
    fake.write_bytes(b"not audio")
    report = TranscriptionIntegrityValidator().evaluate(fake, speech_segments(0, 10))
    assert report.status == IntegrityStatus.UNVERIFIABLE


# --------------------------------------------------------------------------
# On-disk bundles: scan, auto-skip, cache


@pytest.fixture
def lecture(tmp_path, recordings):
    folder = tmp_path / "전사 폴더"
    folder.mkdir()
    mp3 = folder / "기초이론_민법_1주차_1강.mp3"
    shutil.copyfile(recordings["speech"], mp3)
    return mp3


@needs_ffmpeg
@pytest.mark.real_integrity
def test_well_formed_but_incomplete_bundle_is_not_done(lecture):
    write_bundle(lecture, result_of(speech_segments(0, 40)))
    scanned = {item.id: item for item in FileScanner(str(lecture.parent)).scan()}
    assert scanned[lecture.stem].completion_status == BundleStatus.INCOMPLETE


@needs_ffmpeg
@pytest.mark.real_integrity
def test_complete_bundle_is_done_and_cached(lecture, tmp_path):
    write_bundle(lecture, result_of(speech_segments(0, 148)))
    cache = IntegrityCache(tmp_path / "cache")
    counting = TranscriptionIntegrityValidator()
    calls = []
    original = counting.evaluate
    counting.evaluate = lambda *a, **k: calls.append(1) or original(*a, **k)
    checker = BundleIntegrityChecker(counting, cache)
    scanner = FileScanner(str(lecture.parent), integrity_checker=checker)
    assert scanner.check_bundle(lecture) == BundleStatus.DONE
    assert scanner.check_bundle(lecture) == BundleStatus.DONE
    # A fresh process (new checker, same runtime cache) also trusts the entry.
    assert FileScanner(str(lecture.parent), integrity_checker=BundleIntegrityChecker(counting, IntegrityCache(tmp_path / "cache"))).check_bundle(lecture) == BundleStatus.DONE
    assert calls == [1]


@needs_ffmpeg
@pytest.mark.real_integrity
@pytest.mark.parametrize("member", ["json", "mp3", "txt", "srt"])
def test_external_change_invalidates_cached_verdict(lecture, tmp_path, member):
    write_bundle(lecture, result_of(speech_segments(0, 148)))
    checker = BundleIntegrityChecker(cache=IntegrityCache(tmp_path / "cache"))
    assert checker.check(lecture).ok
    if member == "json":
        truncated = result_of(speech_segments(0, 40))
        lecture.with_suffix(".json").write_text(
            json.dumps(truncated.output_payload(), ensure_ascii=False), encoding="utf-8")
        assert checker.check(lecture).status == IntegrityStatus.INCOMPLETE
    else:
        target = lecture if member == "mp3" else lecture.with_suffix("." + member)
        with target.open("ab") as handle:
            handle.write(b"\0" * 10 if member == "mp3" else b"\n")  # must be re-evaluated
        fingerprint = integrity.bundle_fingerprint(lecture)
        assert checker.cache.get(lecture, fingerprint) is None
        assert checker.check(lecture).ok


def test_cache_ignores_other_policy_versions(tmp_path, monkeypatch):
    mp3 = tmp_path / "a.mp3"
    for suffix in (".mp3", ".txt", ".json", ".srt"):
        mp3.with_suffix(suffix).write_text("x", encoding="utf-8")
    cache = IntegrityCache(tmp_path / "cache")
    fingerprint = integrity.bundle_fingerprint(mp3)
    cache.put(mp3, fingerprint, IntegrityReport(IntegrityStatus.VALID))
    assert IntegrityCache(tmp_path / "cache").get(mp3, fingerprint).ok
    monkeypatch.setattr(integrity, "POLICY_VERSION", integrity.POLICY_VERSION + 1)
    assert IntegrityCache(tmp_path / "cache").get(mp3, fingerprint) is None


def test_unverifiable_verdicts_are_not_cached(tmp_path):
    mp3 = tmp_path / "a.mp3"
    for suffix in (".mp3", ".txt", ".json", ".srt"):
        mp3.with_suffix(suffix).write_text("x", encoding="utf-8")
    cache = IntegrityCache(tmp_path / "cache")
    fingerprint = integrity.bundle_fingerprint(mp3)
    cache.put(mp3, fingerprint, IntegrityReport(IntegrityStatus.UNVERIFIABLE, "INTEGRITY_VERIFICATION_UNAVAILABLE"))
    assert cache.get(mp3, fingerprint) is None


@pytest.mark.real_integrity
def test_fake_source_bundle_is_never_done(tmp_path):
    mp3 = tmp_path / "lecture.mp3"
    mp3.write_bytes(b"mp3")
    write_bundle(mp3, result_of([seg(0, 1, "안녕하세요")]))
    assert FileScanner(str(tmp_path)).check_bundle(mp3) == BundleStatus.INVALID_RESULT


# --------------------------------------------------------------------------
# Runner: DONE gate, preservation, auto-skip, partial failure, Stop


class ScriptedEngine:
    def __init__(self, results):
        self.results = dict(results)
        self.calls = []
        self.rejected = []
        self.committed = []

    def transcribe(self, source_path, token, event_callback, progress_callback):
        self.calls.append(Path(source_path).name)
        value = self.results[Path(source_path).name]
        if callable(value):
            value = value(token)
        return value

    def output_rejected(self, source_path):
        self.rejected.append(Path(source_path).name)

    def output_committed(self, source_path):
        self.committed.append(Path(source_path).name)


def run_job(tmp_path, folder, file_ids, engine, *, force=False, notified=None, checker=None):
    manager = JobManager(str(tmp_path / "jobs.json"))
    job = manager.create_job(str(folder), file_ids, force_retranscribe=force)
    runner = TranscriptionRunner(
        manager, lambda _job: engine, integrity_checker=checker,
        file_completed_callback=(lambda *args: notified.append(args[1])) if notified is not None else None,
    )
    runner.run(job.job_id, CancellationToken())
    return manager.get_job(job.job_id)


@pytest.fixture
def two_lectures(tmp_path, recordings):
    folder = tmp_path / "강의"
    folder.mkdir()
    a = folder / "A강.mp3"
    b = folder / "B강.mp3"
    shutil.copyfile(recordings["speech"], a)
    shutil.copyfile(recordings["tail_silence"], b)
    return folder, a, b


@needs_ffmpeg
@pytest.mark.real_integrity
def test_incomplete_result_fails_and_complete_neighbour_is_done(tmp_path, two_lectures, monkeypatch):
    from src.services import transcription_runner

    monkeypatch.setattr(transcription_runner, "get_app_data_dir", lambda: tmp_path)
    folder, a, b = two_lectures
    engine = ScriptedEngine({
        a.name: result_of(speech_segments(0, 40)),   # stops early, speech continues
        b.name: result_of(speech_segments(0, 60)),   # silence after: complete
    })
    notified = []
    job = run_job(tmp_path, folder, [a.stem, b.stem], engine, notified=notified)
    assert job.files == {a.stem: FileStatus.FAILED, b.stem: FileStatus.DONE}
    assert job.status == FileStatus.FAILED and job.batch_completed is True
    assert not a.with_suffix(".txt").exists() and not a.with_suffix(".json").exists()
    assert b.with_suffix(".json").exists()
    assert notified == [b.stem]  # no completion notice for the incomplete file
    assert engine.rejected == [a.name] and engine.committed == [b.name]
    record = json.loads((tmp_path / "logs/core.log").read_text(encoding="utf-8"))
    assert record["code"] == "TRANSCRIPTION_INCOMPLETE"
    assert record["source_duration"] > record["last_segment_end"] == 40
    assert record["integrity_failure_reason"] == "voice-like audio in an untranscribed gap"
    errors = [e for e in job.events if e.file_id == a.stem and e.level == "error"]
    assert errors and "음성 누락 구간" in errors[-1].message
    assert any(e.category == "Integrity" and e.file_id == a.stem for e in job.events)
    # No staged/backup leftovers next to the user's files.
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [a.name, b.name, b.stem + ".txt", b.stem + ".json", b.stem + ".srt"])


@needs_ffmpeg
@pytest.mark.real_integrity
def test_existing_good_bundle_survives_incomplete_retranscription(tmp_path, lecture):
    write_bundle(lecture, result_of(speech_segments(0, 148)))
    before = {s: lecture.with_suffix(s).read_bytes() for s in (".txt", ".json", ".srt")}
    engine = ScriptedEngine({lecture.name: result_of(speech_segments(0, 40))})
    job = run_job(tmp_path, lecture.parent, [lecture.stem], engine, force=True)
    assert job.files[lecture.stem] == FileStatus.FAILED
    assert {s: lecture.with_suffix(s).read_bytes() for s in before} == before


@needs_ffmpeg
@pytest.mark.real_integrity
def test_existing_incomplete_bundle_is_not_auto_skipped(tmp_path, lecture):
    write_bundle(lecture, result_of(speech_segments(0, 40)))
    engine = ScriptedEngine({lecture.name: result_of(speech_segments(0, 148))})
    job = run_job(tmp_path, lecture.parent, [lecture.stem], engine)
    assert engine.calls == [lecture.name]
    assert job.files[lecture.stem] == FileStatus.DONE
    assert FileScanner(str(lecture.parent)).check_bundle(lecture) == BundleStatus.DONE


@needs_ffmpeg
@pytest.mark.real_integrity
def test_complete_bundle_is_still_auto_skipped(tmp_path, lecture):
    write_bundle(lecture, result_of(speech_segments(0, 148)))
    engine = ScriptedEngine({})
    job = run_job(tmp_path, lecture.parent, [lecture.stem], engine)
    assert engine.calls == [] and job.files[lecture.stem] == FileStatus.DONE


@needs_ffmpeg
@pytest.mark.real_integrity
def test_completion_verdict_is_recorded_for_scans(tmp_path, lecture):
    engine = ScriptedEngine({lecture.name: result_of(speech_segments(0, 148))})
    run_job(tmp_path, lecture.parent, [lecture.stem], engine)
    report = integrity.default_bundle_checker().cache.get(lecture, integrity.bundle_fingerprint(lecture))
    assert report is not None and report.ok


@pytest.mark.real_integrity
def test_unverifiable_result_is_failed_not_done(tmp_path):
    mp3 = tmp_path / "lecture.mp3"
    mp3.write_bytes(b"mp3")
    engine = ScriptedEngine({mp3.name: result_of([seg(0, 1, "안녕하세요")])})
    job = run_job(tmp_path, tmp_path, [mp3.stem], engine)
    assert job.files[mp3.stem] == FileStatus.FAILED
    assert engine.rejected == []  # an unverifiable result keeps a Colab cache
    assert not mp3.with_suffix(".txt").exists()


def test_stop_during_integrity_verification_keeps_stop_semantics(tmp_path):
    mp3 = tmp_path / "lecture.mp3"
    mp3.write_bytes(b"mp3")
    token_box = {}

    class StopWhileVerifying:
        def evaluate(self, source_path, segments, *, engine_decoded_seconds=None):
            token_box["token"].request_stop()
            return IntegrityReport(IntegrityStatus.VALID)

    checker = SimpleNamespace(validator=StopWhileVerifying(), record=lambda *a: None,
                              check=lambda p: IntegrityReport(IntegrityStatus.INCOMPLETE))
    manager = JobManager(str(tmp_path / "jobs.json"))
    job = manager.create_job(str(tmp_path), [mp3.stem])
    engine = ScriptedEngine({mp3.name: result_of([seg(0, 1, "안녕하세요")])})
    runner = TranscriptionRunner(manager, lambda _job: engine, integrity_checker=checker)
    token = CancellationToken()
    token_box["token"] = token
    runner.run(job.job_id, token)
    finished = manager.get_job(job.job_id)
    assert finished.files[mp3.stem] == FileStatus.STOPPED and finished.status == FileStatus.STOPPED
    assert not mp3.with_suffix(".txt").exists()


# --------------------------------------------------------------------------
# Colab-shaped merged results (shared gate, cache release)


@needs_ffmpeg
@pytest.mark.real_integrity
@pytest.mark.parametrize(
    "segments, code",
    [
        # 150 s = chunks of 60 s + 30 s remainder; remainder chunk missing.
        (speech_segments(0, 120), "TRANSCRIPTION_INCOMPLETE"),
        # middle chunk missing from the merge.
        (speech_segments(0, 60) + speech_segments(120, 148), "TRANSCRIPTION_INCOMPLETE"),
        # chunk merged twice (duplicate offsets).
        (speech_segments(0, 60) + speech_segments(0, 60) + speech_segments(60, 148), "SEGMENT_TIMELINE_INVALID"),
        # HTTP 200 chunk response covering only its first 10 s.
        (speech_segments(0, 70) + speech_segments(120, 148), "TRANSCRIPTION_INCOMPLETE"),
    ],
    ids=["missing-remainder", "missing-chunk", "duplicate-chunk", "short-200-response"],
)
def test_colab_shaped_merged_results_are_rejected_and_cache_released(tmp_path, lecture, segments, code):
    engine = ScriptedEngine({lecture.name: result_of(segments)})
    job = run_job(tmp_path, lecture.parent, [lecture.stem], engine)
    assert job.files[lecture.stem] == FileStatus.FAILED
    assert engine.rejected == [lecture.name]
    assert any(code in e.message for e in job.events if e.category == "Integrity")


def test_official_colab_output_rejected_releases_the_chunk_cache():
    from src.engines.official_colab import OfficialColabJobEngine

    released = []
    pipeline = SimpleNamespace(release_cache=lambda path: released.append(path) or True)
    engine = OfficialColabJobEngine(None, None, pipeline_factory=lambda *_: pipeline)
    assert engine.output_rejected("x.mp3") is True and released == ["x.mp3"]


# --------------------------------------------------------------------------
# Drive


def test_incomplete_result_is_not_uploaded_to_drive(tmp_path):
    from test_drive_destination import MockGoogle, Auth, done_job
    from src.services.drive import DRIVE_INTEGRITY_BLOCKED_MESSAGE, DriveUploadService
    from src.services.drive_destination import DriveDestinationService, DriveFolderSelection
    from src.services.settings import SettingsManager
    from src.domain.models import DriveStatus

    sdk = MockGoogle()
    auth = Auth(sdk)
    settings = SettingsManager(tmp_path / "settings.json")
    DriveDestinationService(auth, settings).select(DriveFolderSelection(folder_id="alpha", account_id="account-A"))
    manager, job, stem, folder = done_job(tmp_path, settings)
    blocked = SimpleNamespace(check=lambda path: IntegrityReport(IntegrityStatus.INCOMPLETE, "TRANSCRIPTION_INCOMPLETE"))
    state = DriveUploadService(manager, auth, settings, integrity_checker=blocked).upload(job.job_id, stem)
    assert state.status == DriveStatus.FAILED and state.error == DRIVE_INTEGRITY_BLOCKED_MESSAGE
    assert sdk.created == [] and sdk.updated == []
    assert manager.get_job(job.job_id).files[stem] == FileStatus.DONE  # Drive never rewrites Local state
    allowed = SimpleNamespace(check=lambda path: IntegrityReport(IntegrityStatus.VALID))
    assert DriveUploadService(manager, auth, settings, integrity_checker=allowed).retry(job.job_id, stem).status == DriveStatus.DONE


# --------------------------------------------------------------------------
# Local Runtime worker: verified decode (Defect A mitigation)


@pytest.fixture(autouse=True)
def controlled_input_policy(monkeypatch):
    from src import local_runtime_main as worker
    from src.engines import local_whisper as core
    monkeypatch.setattr(worker, "independent_seconds", lambda path: 3327.24)
    monkeypatch.setattr(core.local_input, "BACKOFF", (0, 0))
    monkeypatch.setattr(core.local_input, "STABLE_INTERVAL", 0)
    monkeypatch.setattr(core, "resolve_ffmpeg_path", lambda: sys.executable)


def _completed(stdout, stderr, returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


HEADER = b"Input #0, mp3, from 'x.mp3':\n  Duration: 00:55:27.24, start: 0.025057, bitrate: 192 kb/s\n"


def test_worker_rejects_a_short_decode_that_exited_zero():
    from src import local_runtime_main as worker

    short_pcm = b"\0\0" * (16000 * 427)
    with pytest.raises(worker.AudioDecodeIncomplete) as caught:
        worker._load_verified_audio(Path("x.mp3"), sys.executable, run=lambda *a, **k: _completed(short_pcm, HEADER + b"[mp3 @ 0] read error\n"))
    assert caught.value.decoded_seconds == pytest.approx(427.0)
    assert caught.value.header_seconds == pytest.approx(3327.24)
    failure = worker._failure(caught.value)
    assert failure["error"]["code"] == "AUDIO_DECODE_INCOMPLETE"
    assert "read error" in failure["error"]["message"]


def test_worker_passes_a_complete_decode_with_its_facts():
    from src import local_runtime_main as worker

    pcm = b"\x01\x00" * (16000 * 3327)
    audio, facts = worker._load_verified_audio(Path("x.mp3"), sys.executable, run=lambda *a, **k: _completed(pcm, HEADER))
    assert len(audio) == 16000 * 3327 and audio.dtype.name == "float32"
    assert facts["decoded_seconds"] == 3327.0 and facts["header_seconds"] == 3327.24
    assert facts["expected_seconds"] == 3327.24 and facts["sample_count"] == len(pcm)//2


@pytest.mark.parametrize("exit_code,stderr,tail", [
    (0, HEADER + b"[mp3 @ 0] read error", "[redacted]\nread error"),
    (7, b"title: private lecture text\nAuthorization: Bearer secret\n"
        b"https://user:password@example.org/?api_key=secret\n" + b"x" * 4000
        + b"\nC:/Users/private/input.mp3\nHeader missing", "[redacted]\nHeader missing"),
    (2, b"", ""),
])
def test_decode_failure_reaches_core_log(tmp_path, monkeypatch, exit_code, stderr, tail):
    from src import local_runtime_main as worker
    from src.engines.local_whisper import LocalWhisperEngine
    from src.services import transcription_runner

    monkeypatch.setattr(transcription_runner, "get_app_data_dir", lambda: tmp_path)
    source = tmp_path / "private.mp3"
    source.write_bytes(b"x")
    with pytest.raises((worker.AudioDecodeIncomplete, worker.FFmpegDecodeFailed)) as caught:
        worker._load_verified_audio(source, sys.executable, run=lambda *a, **kw: _completed(b"", stderr, exit_code))
    response = worker._failure(caught.value)

    def popen(command, stdout, **kwargs):
        stdout.write(json.dumps(response).encode())
        return SimpleNamespace(wait=lambda timeout: 1)

    engine = LocalWhisperEngine(runtime_dir=tmp_path, popen=popen)
    monkeypatch.setattr(engine, "_runtime", lambda: SimpleNamespace(executable=source, source_head="a" * 40))
    job = run_job(tmp_path, tmp_path, [source.stem], engine)
    assert job.files[source.stem] == FileStatus.FAILED
    record = json.loads((tmp_path / "logs/core.log").read_text(encoding="utf-8"))
    assert record["job_id"] == job.job_id and record["engine"] == job.engine
    assert record["timestamp"] and record["runtime_source_head"] == "a" * 40
    assert record["ffmpeg_exit_code"] == exit_code and record["ffmpeg_stderr_tail"] == tail
    assert record["code"] == ("AUDIO_DECODE_INCOMPLETE" if exit_code == 0 else "FFMPEG_DECODE_FAILED")
    assert record["decoded_seconds"] == 0
    if exit_code == 0:
        assert record["header_seconds"] == record["duration_difference"] == 3327.24
    for secret in ("secret", "private", "password", "api_key", "Authorization", "lecture text"):
        assert secret not in json.dumps(record)


@pytest.mark.real_integrity
@pytest.mark.parametrize("broken_log", [False, True])
def test_integrity_probe_failure_diagnostic(tmp_path, monkeypatch, broken_log):
    from src.services import transcription_runner

    monkeypatch.setattr(transcription_runner, "get_app_data_dir", lambda: tmp_path)
    if broken_log:
        (tmp_path / "logs").write_text("blocked")
    mp3 = tmp_path / "private.mp3"
    mp3.write_bytes(b"invalid")
    engine = ScriptedEngine({mp3.name: result_of([seg(0, 1, "private transcript")])})
    job = run_job(tmp_path, tmp_path, [mp3.stem], engine)
    assert job.files[mp3.stem] == FileStatus.FAILED
    if not broken_log:
        text = (tmp_path / "logs/core.log").read_text(encoding="utf-8")
        record = json.loads(text)
        assert record["code"] == "INTEGRITY_VERIFICATION_UNAVAILABLE"
        assert record["integrity_failure_reason"] == "source duration unavailable"
        assert "source_duration" not in record and "private" not in text


def test_worker_uses_whispers_exact_decode_command(monkeypatch):
    from src import local_runtime_main as worker

    monkeypatch.setattr(worker, "independent_seconds", lambda path: 1.0)
    seen = []
    worker._load_verified_audio(Path("강의 1.mp3"), sys.executable, run=lambda cmd, **k: seen.append(cmd) or _completed(b"\0\0" * 16000, b""))
    assert seen == [[sys.executable, "-nostdin", "-threads", "0", "-i", "강의 1.mp3", "-f", "s16le",
                     "-ac", "1", "-acodec", "pcm_s16le", "-ar", "16000", "-"]]


def test_core_maps_worker_decode_failure_to_a_specific_failed_file(tmp_path):
    from src.engines.local_whisper import LocalWhisperEngine, PROTOCOL_VERSION

    response = {"protocol_version": PROTOCOL_VERSION, "ok": False, "status": "FAILED",
                "error": {"code": "AUDIO_DECODE_INCOMPLETE", "message": "decoded 427.000s of 3327.240s declared",
                          "decoded_seconds": 427.0, "header_seconds": 3327.24}}

    class Process:
        pid = None

        def __init__(self, stdout):
            stdout.write((json.dumps(response) + "\n").encode("utf-8"))

        def wait(self, timeout=None):
            return 1

    engine = LocalWhisperEngine(
        runtime_dir=tmp_path,
        popen=lambda command, stdout, **kwargs: Process(stdout),
        core_source_head=None,
    )
    engine._runtime = lambda: SimpleNamespace(executable=Path(sys.executable))
    source = tmp_path / "a.mp3"
    source.write_bytes(b"x")
    with pytest.raises(EngineError) as caught:
        engine.transcribe(source, CancellationToken(), lambda *a: None, lambda *a: None)
    assert caught.value.code == "AUDIO_DECODE_INCOMPLETE" and caught.value.fatal is False
    assert "원본 길이 55분 27초" in caught.value.user_message
    assert "읽은 길이 7분 07초" in caught.value.user_message


# --------------------------------------------------------------------------
# Gate C: cache records are never trusted for bytes they did not judge


def _bundle_files(tmp_path):
    mp3 = tmp_path / "a.mp3"
    for suffix in (".mp3", ".txt", ".srt"):
        mp3.with_suffix(suffix).write_text("x", encoding="utf-8")
    payload = result_of([seg(0, 1, "안녕하세요")]).output_payload()
    mp3.with_suffix(".json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return mp3, payload


def test_change_during_evaluation_is_not_cached(tmp_path):
    mp3, _ = _bundle_files(tmp_path)

    class EditsWhileJudging:
        def evaluate(self, source_path, segments, *, engine_decoded_seconds=None):
            mp3.with_suffix(".txt").write_text("changed while judging", encoding="utf-8")
            return IntegrityReport(IntegrityStatus.VALID)

    checker = BundleIntegrityChecker(EditsWhileJudging(), IntegrityCache(tmp_path / "cache"))
    checker.check(mp3)
    assert checker.cache.get(mp3, integrity.bundle_fingerprint(mp3)) is None


def test_completion_record_requires_the_committed_json(tmp_path):
    mp3, payload = _bundle_files(tmp_path)
    checker = BundleIntegrityChecker(cache=IntegrityCache(tmp_path / "cache"))
    other = result_of([seg(0, 1, "다른 결과")]).output_payload()
    checker.record(mp3, IntegrityReport(IntegrityStatus.VALID), other)
    assert checker.cache.get(mp3, integrity.bundle_fingerprint(mp3)) is None
    checker.record(mp3, IntegrityReport(IntegrityStatus.VALID), payload)
    assert checker.cache.get(mp3, integrity.bundle_fingerprint(mp3)).ok


def test_newer_incomplete_verdict_replaces_an_older_valid_entry(tmp_path):
    mp3, _ = _bundle_files(tmp_path)
    cache = IntegrityCache(tmp_path / "cache")
    old_fingerprint = integrity.bundle_fingerprint(mp3)
    cache.put(mp3, old_fingerprint, IntegrityReport(IntegrityStatus.VALID))
    mp3.with_suffix(".srt").write_text("changed", encoding="utf-8")
    new_fingerprint = integrity.bundle_fingerprint(mp3)
    assert cache.get(mp3, new_fingerprint) is None
    cache.put(mp3, new_fingerprint, IntegrityReport(IntegrityStatus.INCOMPLETE, "TRANSCRIPTION_INCOMPLETE"))
    assert IntegrityCache(tmp_path / "cache").get(mp3, new_fingerprint).status == IntegrityStatus.INCOMPLETE
    assert IntegrityCache(tmp_path / "cache").get(mp3, old_fingerprint) is None


def test_test_stand_in_checker_is_not_part_of_the_product():
    source = Path(integrity.__file__).resolve().parents[1]
    for path in source.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "_TrustingIntegrity" not in text and "test_stand_in" not in text, path
    assert type(integrity.BundleIntegrityChecker().validator) is TranscriptionIntegrityValidator


# --------------------------------------------------------------------------
# Gate A: the verified PCM is the exact Whisper input


def _decode_with(pcm, header=HEADER):
    from src import local_runtime_main as worker

    original = worker._load_verified_audio
    decoded = []

    def decode(path, ffmpeg):
        audio, facts = original(path, sys.executable, run=lambda *a, **k: _completed(pcm, header))
        decoded.append(audio)
        return audio, facts

    return decode, decoded


def test_worker_passes_the_same_verified_pcm_to_whisper_including_fp16_fallback(tmp_path, monkeypatch):
    from src import local_runtime_main as worker
    from src.engines.local_whisper import LocalWhisperEngine
    from test_local_and_output import FakeCuda, FakeModel, FakeWhisper

    source = tmp_path / "강의.mp3"
    source.write_bytes(b"x")
    (tmp_path / "out").mkdir()
    decode, decoded = _decode_with(b"\x01\x00" * (16000 * 3327))
    monkeypatch.setattr(worker, "_load_verified_audio", decode)
    model = FakeModel(failure=RuntimeError("float16 operation failed"))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=FakeCuda(True)))
    monkeypatch.setitem(sys.modules, "whisper", FakeWhisper(model))
    response = worker._transcribe({"ffmpeg_path": sys.executable, "input_path": str(source), "output_dir": str(tmp_path / "out"),
                                   "options": dict(LocalWhisperEngine.TRANSCRIBE_OPTIONS)})
    assert len(decoded) == 1  # decoded once
    assert [call[0] is decoded[0] for call in model.calls] == [True, True]  # never a path
    assert [call[1]["fp16"] for call in model.calls] == [True, False]
    assert response["audio"]["decoded_seconds"] == 3327.0 and response["audio"]["header_seconds"] == 3327.24
    assert response["audio"]["expected_seconds"] == 3327.24


def test_worker_short_decode_never_loads_or_runs_whisper(tmp_path, monkeypatch):
    from src import local_runtime_main as worker
    from test_local_and_output import FakeCuda, FakeModel, FakeWhisper

    source = tmp_path / "강의.mp3"
    source.write_bytes(b"x")
    (tmp_path / "out").mkdir()
    decode, _ = _decode_with(b"\0\0" * (16000 * 427))
    monkeypatch.setattr(worker, "_load_verified_audio", decode)
    model = FakeModel()
    whisper = FakeWhisper(model)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=FakeCuda(True)))
    monkeypatch.setitem(sys.modules, "whisper", whisper)
    with pytest.raises(worker.AudioDecodeIncomplete):
        worker._transcribe({"ffmpeg_path": sys.executable, "input_path": str(source), "output_dir": str(tmp_path / "out"), "options": {}})
    assert whisper.loads == [] and model.calls == []
    assert list((tmp_path / "out").iterdir()) == []


def test_worker_tolerates_mp3_padding_and_header_estimation():
    from src import local_runtime_main as worker

    for decoded in (3327.24 - 4.9, 3327.24 * 0.995 + 0.5, 3327.24 + 1.0):
        pcm = b"\0\0" * int(16000 * decoded)
        worker._load_verified_audio(Path("x.mp3"), sys.executable, run=lambda *a, **k: _completed(pcm, HEADER))
    with pytest.raises(worker.AudioDecodeIncomplete):
        pcm = b"\0\0" * int(16000 * (3327.24 * 0.97))
        worker._load_verified_audio(Path("x.mp3"), sys.executable, run=lambda *a, **k: _completed(pcm, HEADER))


def test_worker_reports_ffmpeg_exit_code_failures_with_stderr():
    from src import local_runtime_main as worker

    with pytest.raises(RuntimeError, match="Invalid data found"):
        worker._load_verified_audio(Path("x.mp3"), sys.executable, run=lambda *a, **k: _completed(b"", b"Invalid data found when processing input", 1))


# --------------------------------------------------------------------------
# Gate B: Job create, Retry and Drive through the real checker


API_COURSE, API_SUBJECT = "기초이론", "부동산학개론"


@pytest.fixture
def api(tmp_path, monkeypatch):
    import src.api.routes as routes
    from fastapi.testclient import TestClient
    from src.main import app
    from src.services.settings import SettingsManager

    monkeypatch.setattr(routes, "job_manager", JobManager(str(tmp_path / "jobs.json")))
    monkeypatch.setattr(routes, "settings_manager", SettingsManager(tmp_path / "settings.json"))
    return routes, TestClient(app, base_url="http://127.0.0.1:8000")


@pytest.fixture
def api_folder(tmp_path, recordings):
    folder = tmp_path / "API 강의"
    folder.mkdir()
    incomplete = folder / f"{API_COURSE}_{API_SUBJECT}_1주차_1강.mp3"
    complete = folder / f"{API_COURSE}_{API_SUBJECT}_1주차_2강.mp3"
    shutil.copyfile(recordings["speech"], incomplete)
    shutil.copyfile(recordings["speech"], complete)
    write_bundle(incomplete, result_of(speech_segments(0, 40)))   # well formed, stops early
    write_bundle(complete, result_of(speech_segments(0, 148)))
    return folder, incomplete, complete


@needs_ffmpeg
@pytest.mark.real_integrity
def test_job_create_includes_incomplete_bundle_and_skips_complete_one(api, api_folder):
    _, client = api
    folder, incomplete, complete = api_folder
    response = client.post("/api/jobs", json={
        "folder": str(folder), "course": API_COURSE, "subject": API_SUBJECT, "week": 1,
        "scope": "all_incomplete",
    })
    assert response.status_code == 200, response.text
    assert set(response.json()["files"]) == {incomplete.stem}
    selected = client.post("/api/jobs", json={
        "folder": str(folder), "course": API_COURSE, "subject": API_SUBJECT, "week": 1,
        "file_ids": [complete.stem],
    })
    assert selected.status_code == 400  # a verified complete bundle is not re-transcribed


@needs_ffmpeg
@pytest.mark.real_integrity
def test_retry_rechecks_the_current_bundle(api, api_folder):
    routes, client = api
    folder, incomplete, complete = api_folder
    job = routes.job_manager.create_job(str(folder), [incomplete.stem, complete.stem])
    job.files = {incomplete.stem: FileStatus.FAILED, complete.stem: FileStatus.FAILED}
    job.status = FileStatus.FAILED
    routes.job_manager.update_job(job)
    started = []
    routes_start = routes.execution_service.start
    routes.execution_service.start = lambda job_id: started.append(job_id) or True
    try:
        response = client.post(f"/api/jobs/{job.job_id}/action", json={"action": "retry"})
    finally:
        routes.execution_service.start = routes_start
    assert response.status_code == 200, response.text
    files = routes.job_manager.get_job(job.job_id).files
    assert files == {incomplete.stem: FileStatus.WAITING, complete.stem: FileStatus.DONE}


@needs_ffmpeg
@pytest.mark.real_integrity
def test_drive_blocks_incomplete_upload_with_the_real_checker(tmp_path, recordings):
    from test_drive_destination import MockGoogle, Auth, done_job
    from src.services.drive import DRIVE_INTEGRITY_BLOCKED_MESSAGE, DriveUploadService
    from src.services.drive_destination import DriveDestinationService, DriveFolderSelection
    from src.services.settings import SettingsManager
    from src.domain.models import DriveStatus

    sdk = MockGoogle()
    auth = Auth(sdk)
    settings = SettingsManager(tmp_path / "settings.json")
    DriveDestinationService(auth, settings).select(DriveFolderSelection(folder_id="alpha", account_id="account-A"))
    manager, job, stem, folder = done_job(tmp_path, settings)
    mp3 = folder / f"{stem}.mp3"
    shutil.copyfile(recordings["speech"], mp3)
    write_bundle(mp3, result_of(speech_segments(0, 40)))
    state = DriveUploadService(manager, auth, settings).upload(job.job_id, stem)
    assert state.status == DriveStatus.FAILED and state.error == DRIVE_INTEGRITY_BLOCKED_MESSAGE
    assert sdk.created == [] and sdk.updated == []
    write_bundle(mp3, result_of(speech_segments(0, 148)))
    assert DriveUploadService(manager, auth, settings).retry(job.job_id, stem).status == DriveStatus.DONE
