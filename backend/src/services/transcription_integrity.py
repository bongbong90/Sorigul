"""Transcription integrity: does a result cover the speech in its source audio?

``OutputBundleValidator`` answers "are the TXT/JSON/SRT files well formed?".
This module answers a different question that the structural check cannot:
"did the engine transcribe the whole recording?" (P0, 2026-12-12: two Local
Whisper results stopped at 12.8 % and 58.9 % of the lecture and were still
committed as DONE and later auto-skipped).

A result is VALID only if
  * the source duration is known (mutagen header, else a full ffmpeg decode),
  * the segment timeline is plausible for that duration, and
  * no gap without transcribed text (leading, internal or trailing) of at
    least GAP_CANDIDATE_SECONDS contains a substantial amount of voice-like
    audio.

Voice activity is estimated with the bundled ffmpeg only (no new model, no
paid service): band-limited (150-4000 Hz) RMS per 50 ms frame, an activity
threshold derived from the file's own transcribed speech, and a per-second
modulation test so steady hum or tones are not counted as speech. It is an
auxiliary signal, used only inside gaps the engine left empty; it never
proves that every word was transcribed.

Verdicts for on-disk bundles are cached in Sorigul's runtime data, keyed by
the MP3 and TXT/JSON/SRT size + mtime and the policy version, so folder
refreshes do not decode audio again.
"""

import hashlib
import json
import logging
import math
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from src.domain.transcription import EngineError, ErrorCategory
from src.services.audio_metadata import AudioMetadataService
from src.utils.ffmpeg_runtime import resolve_ffmpeg_path
from src.utils.paths import get_app_data_dir


logger = logging.getLogger(__name__)

# Bump whenever a rule or threshold below changes: cached verdicts of an
# older policy are then re-evaluated instead of trusted.
POLICY_VERSION = 1

# Gaps shorter than this are never judged. Calibrated on 44 complete real
# lecture results (2026-12-12): trailing gaps were 0-14 s, and only two
# internal gaps reached 20 s (both genuine pauses, voiced share 0.0 / 0.2).
GAP_CANDIDATE_SECONDS = 20.0
# Segment timestamps are rounded and words fade in/out: trim gap edges.
EDGE_MARGIN_SECONDS = 0.5
# A gap fails when it holds at least MISSING_SPEECH_MIN_SECONDS of
# voice-like audio that is at least MISSING_SPEECH_MIN_RATIO of the gap, or
# when it holds MISSING_SPEECH_ABSOLUTE_SECONDS of voice-like audio at all.
# Truncated results measured 0.87-0.96; genuine pauses 0.0-0.2.
MISSING_SPEECH_MIN_SECONDS = 15.0
MISSING_SPEECH_MIN_RATIO = 0.5
MISSING_SPEECH_ABSOLUTE_SECONDS = 120.0
# Whisper decodes 30 s windows; an end within one window past the audio is
# a known tail hallucination (kept with a warning by the Colab normalizer),
# anything further means the timeline does not belong to this audio.
END_OVERSHOOT_TOLERANCE_SECONDS = 30.0
# Segments may touch or overlap slightly; a larger overlap means duplicated
# or mis-offset content.
OVERLAP_TOLERANCE_SECONDS = 5.0
# An engine that reports how much audio it decoded may fall short of the
# container duration only by encoder padding / header estimation error.
DECODED_SHORTFALL_MIN_SECONDS = 5.0
DECODED_SHORTFALL_RATIO = 0.02

SAMPLE_RATE = 16000
FRAME_SAMPLES = 800  # 50 ms
FRAME_SECONDS = FRAME_SAMPLES / SAMPLE_RATE
BLOCK_FRAMES = 20  # 1 s
ACTIVE_FRAME_SHARE = 0.3
MODULATION_DB = 6.0
ABSOLUTE_FLOOR_DB = -50.0
FLOOR_MARGIN_DB = 10.0
SPEECH_SPAN_DB = 25.0
SILENT_DB = -120.0
REFERENCE_WINDOWS = 6
REFERENCE_WINDOW_SECONDS = 20.0
# More gaps than this are analysed from one full decode instead of one
# ffmpeg run per gap.
PER_GAP_RUN_LIMIT = 12
FFMPEG_TIMEOUT_SECONDS = 600
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_LEVEL_KEY = "lavfi.astats.Overall.RMS_level="

INCOMPLETE_MESSAGE = "전사 결과에서 음성 누락 구간이 확인되어 완료 처리하지 않았습니다. 다시 전사해 주세요."
TIMELINE_MESSAGE = "전사 결과의 시간 정보가 원본 오디오와 맞지 않아 완료 처리하지 않았습니다. 다시 전사해 주세요."
UNVERIFIABLE_MESSAGE = "원본 오디오를 확인하지 못해 전사 결과의 완전성을 검증할 수 없었습니다. 완료 처리하지 않았습니다."

# Codes the runner treats as "this result must not be reused" (a Colab chunk
# cache that produced it is released so a Retry transcribes again).
REJECTED_RESULT_CODES = frozenset(
    {"TRANSCRIPTION_INCOMPLETE", "SEGMENT_TIMELINE_INVALID", "AUDIO_DURATION_MISMATCH"}
)


class IntegrityStatus(str, Enum):
    VALID = "VALID"
    INCOMPLETE = "INCOMPLETE"
    TIMELINE_INVALID = "TIMELINE_INVALID"
    UNVERIFIABLE = "UNVERIFIABLE"


class AudioAnalysisUnavailable(Exception):
    """ffmpeg is missing, failed, timed out or produced no readable levels."""


@dataclass(frozen=True)
class GapFinding:
    kind: str  # leading | internal | trailing | whole
    start: float
    end: float
    analysed_seconds: float
    voiced_seconds: float

    @property
    def length(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def voiced_ratio(self) -> float:
        return self.voiced_seconds / self.analysed_seconds if self.analysed_seconds > 0 else 0.0

    @property
    def missing_speech(self) -> bool:
        if self.length < GAP_CANDIDATE_SECONDS:
            return False
        if self.voiced_seconds >= MISSING_SPEECH_ABSOLUTE_SECONDS:
            return True
        return (
            self.voiced_seconds >= MISSING_SPEECH_MIN_SECONDS
            and self.voiced_ratio >= MISSING_SPEECH_MIN_RATIO
        )

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "analysed_seconds": round(self.analysed_seconds, 2),
            "voiced_seconds": round(self.voiced_seconds, 2),
            "voiced_ratio": round(self.voiced_ratio, 3),
            "missing_speech": self.missing_speech,
        }


@dataclass(frozen=True)
class IntegrityReport:
    status: IntegrityStatus
    code: Optional[str] = None
    diagnostics: Dict[str, object] = field(default_factory=dict)
    gaps: Tuple[GapFinding, ...] = ()
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == IntegrityStatus.VALID

    def as_dict(self) -> dict:
        return {
            "policy_version": POLICY_VERSION,
            "status": self.status.value,
            "code": self.code,
            "detail": self.detail,
            "diagnostics": dict(self.diagnostics),
            "gaps": [gap.as_dict() for gap in self.gaps],
        }

    @classmethod
    def from_dict(cls, value: dict) -> "IntegrityReport":
        gaps = tuple(
            GapFinding(
                kind=str(item["kind"]),
                start=float(item["start"]),
                end=float(item["end"]),
                analysed_seconds=float(item["analysed_seconds"]),
                voiced_seconds=float(item["voiced_seconds"]),
            )
            for item in value.get("gaps", [])
        )
        return cls(
            status=IntegrityStatus(value["status"]),
            code=value.get("code"),
            diagnostics=dict(value.get("diagnostics", {})),
            gaps=gaps,
            detail=str(value.get("detail", "")),
        )

    def user_message(self) -> str:
        if self.status == IntegrityStatus.VALID:
            return ""
        if self.status == IntegrityStatus.UNVERIFIABLE:
            return UNVERIFIABLE_MESSAGE
        if self.status == IntegrityStatus.TIMELINE_INVALID:
            return TIMELINE_MESSAGE
        source = self.diagnostics.get("source_duration")
        last = self.diagnostics.get("last_segment_end")
        parts = []
        if isinstance(source, (int, float)):
            parts.append(f"원본 길이 {format_duration(source)}")
        if isinstance(last, (int, float)):
            parts.append(f"마지막 전사 {format_duration(last)}")
        missing = [gap for gap in self.gaps if gap.missing_speech]
        if missing:
            worst = max(missing, key=lambda gap: gap.voiced_seconds)
            if worst.kind == "trailing":
                parts.append(f"미전사 의심 구간 {format_duration(worst.length)}")
            else:
                parts.append(
                    "미전사 의심 구간 "
                    f"{format_duration(worst.start)}~{format_duration(worst.end)}"
                    f" ({format_duration(worst.length)})"
                )
        elif self.code == "AUDIO_DURATION_MISMATCH":
            decoded = self.diagnostics.get("engine_decoded_duration")
            if isinstance(decoded, (int, float)):
                parts.append(f"엔진이 처리한 길이 {format_duration(decoded)}")
        return INCOMPLETE_MESSAGE + (" (" + " · ".join(parts) + ")" if parts else "")

    def to_engine_error(self) -> EngineError:
        # Exception details from probes may contain filenames or metadata.
        # Keep only the validator's own reason and measurements.
        reasons = {
            "source duration unavailable": "source duration unavailable",
            "voice analysis unavailable": "voice analysis unavailable",
            "invalid segment interval": "invalid segment interval",
            "segment end": "segment beyond source duration",
            "duplicated segment": "duplicated segment",
            "segment at": "overlapping segment",
            "engine decoded": "decoded audio shorter than source",
            "voice-like audio in an untranscribed gap": "voice-like audio in an untranscribed gap",
        }
        reason = next((value for prefix, value in reasons.items() if self.detail.startswith(prefix)), self.status.value)
        diagnostic = {"integrity_status": self.status.value, "integrity_failure_reason": reason}
        for key in ("source_duration", "engine_decoded_duration", "decoded_duration", "last_segment_end",
                    "largest_internal_gap", "trailing_gap", "untranscribed_voiced_seconds"):
            value = self.diagnostics.get(key)
            if type(value) in (int, float) and math.isfinite(value):
                diagnostic[key] = value
        if "source_duration" in diagnostic and "engine_decoded_duration" in diagnostic:
            diagnostic["duration_difference"] = round(diagnostic["source_duration"] - diagnostic["engine_decoded_duration"], 3)
        return EngineError(
            self.code or "INTEGRITY_VERIFICATION_UNAVAILABLE",
            ErrorCategory.OUTPUT,
            self.user_message(),
            diagnostic=diagnostic,
            fatal=False,
        )


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}시간 {minutes:02d}분 {secs:02d}초"
    return f"{minutes}분 {secs:02d}초"


def _percentile(values: Sequence[float], share: float) -> float:
    if not values:
        return SILENT_DB
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(share * (len(ordered) - 1))))
    return ordered[index]


def voiced_seconds(levels: Sequence[float], threshold_db: float) -> float:
    """Seconds (1 s blocks) that look like speech: enough frames above the
    activity threshold AND syllable-like level modulation inside the block."""
    voiced = 0
    for offset in range(0, len(levels) - BLOCK_FRAMES + 1, BLOCK_FRAMES):
        block = levels[offset:offset + BLOCK_FRAMES]
        active = sum(level >= threshold_db for level in block) / BLOCK_FRAMES
        modulation = _percentile(block, 0.9) - _percentile(block, 0.2)
        if active >= ACTIVE_FRAME_SHARE and modulation >= MODULATION_DB:
            voiced += 1
    return float(voiced)


class AudioActivityAnalyzer:
    """Per-frame band-limited RMS levels (dBFS) from the bundled ffmpeg."""

    def __init__(
        self,
        ffmpeg_path: Optional[str] = None,
        *,
        run: Callable = subprocess.run,
        timeout_seconds: float = FFMPEG_TIMEOUT_SECONDS,
    ):
        self._ffmpeg_path = ffmpeg_path
        self._run = run
        self._timeout_seconds = timeout_seconds

    def levels(self, source: Path, start: float, duration: Optional[float]) -> List[float]:
        ffmpeg = self._ffmpeg_path or resolve_ffmpeg_path()
        if not ffmpeg:
            raise AudioAnalysisUnavailable("ffmpeg not found")
        chain = (
            f"aresample={SAMPLE_RATE},highpass=f=150,lowpass=f=4000,"
            f"asetnsamples=n={FRAME_SAMPLES}:p=0,"
            "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
            "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
        )
        command = [ffmpeg, "-nostdin", "-hide_banner", "-v", "error"]
        if start > 0:
            command += ["-ss", f"{start:.3f}"]
        if duration is not None:
            command += ["-t", f"{max(duration, FRAME_SECONDS):.3f}"]
        command += ["-i", str(source), "-vn", "-ac", "1", "-af", chain, "-f", "null", "-"]
        try:
            completed = self._run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self._timeout_seconds,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AudioAnalysisUnavailable(str(exc)) from exc
        if completed.returncode != 0:
            tail = (completed.stderr or b"")[-500:].decode("utf-8", errors="replace")
            raise AudioAnalysisUnavailable(f"ffmpeg exit {completed.returncode}: {tail}")
        levels = []
        for line in (completed.stdout or b"").decode("ascii", errors="replace").splitlines():
            if not line.startswith(_LEVEL_KEY):
                continue
            try:
                value = float(line[len(_LEVEL_KEY):])
            except ValueError:
                value = SILENT_DB
            levels.append(max(value, SILENT_DB) if math.isfinite(value) else SILENT_DB)
        return levels


def _speech_intervals(segments: Iterable) -> List[Tuple[float, float]]:
    return sorted(
        (float(segment.start), float(segment.end))
        for segment in segments
        if segment.text.strip()
    )


class TranscriptionIntegrityValidator:
    """Shared Local/Colab completion contract for one result and its source."""

    def __init__(
        self,
        analyzer: Optional[AudioActivityAnalyzer] = None,
        duration_probe: Optional[Callable[[Path], Optional[float]]] = None,
        clock: Callable[[], float] = time.perf_counter,
    ):
        self.analyzer = analyzer or AudioActivityAnalyzer()
        self._duration_probe = duration_probe or AudioMetadataService().duration_seconds
        self._clock = clock

    def evaluate(
        self,
        source_path: Path,
        segments: Sequence,
        *,
        engine_decoded_seconds: Optional[float] = None,
    ) -> IntegrityReport:
        started = self._clock()
        source_path = Path(source_path)
        diagnostics: Dict[str, object] = {"policy_version": POLICY_VERSION}

        def finish(status, code=None, gaps=(), detail=""):
            diagnostics["analysis_seconds"] = round(self._clock() - started, 3)
            return IntegrityReport(status, code, diagnostics, tuple(gaps), detail)

        # 1. Source duration: never assume it.
        duration = None
        try:
            duration = self._duration_probe(source_path)
        except Exception:  # noqa: BLE001 - a probe failure is "unknown"
            duration = None
        if duration is not None and (not math.isfinite(duration) or duration <= 0):
            duration = None
        diagnostics["duration_source"] = "header"
        if duration is None:
            try:
                frames = self.analyzer.levels(source_path, 0.0, None)
            except AudioAnalysisUnavailable as exc:
                return finish(IntegrityStatus.UNVERIFIABLE, "INTEGRITY_VERIFICATION_UNAVAILABLE",
                              detail=f"source duration unavailable: {exc}")
            if not frames:
                return finish(IntegrityStatus.UNVERIFIABLE, "INTEGRITY_VERIFICATION_UNAVAILABLE",
                              detail="source duration unavailable: no decodable audio")
            duration = len(frames) * FRAME_SECONDS
            diagnostics["duration_source"] = "decode"
        diagnostics["source_duration"] = round(duration, 3)

        # 2. Segment timeline.
        ordered = sorted(segments, key=lambda segment: (segment.start, segment.end))
        seen = set()
        running_end = None
        for segment in ordered:
            start, end = float(segment.start), float(segment.end)
            if not (math.isfinite(start) and math.isfinite(end)) or start < 0 or end < start:
                return finish(IntegrityStatus.TIMELINE_INVALID, "SEGMENT_TIMELINE_INVALID",
                              detail=f"invalid segment interval {start}-{end}")
            if end > duration + END_OVERSHOOT_TOLERANCE_SECONDS:
                return finish(IntegrityStatus.TIMELINE_INVALID, "SEGMENT_TIMELINE_INVALID",
                              detail=f"segment end {end:.2f}s beyond source {duration:.2f}s")
            key = (round(start, 2), round(end, 2), segment.text)
            if segment.text.strip() and key in seen:
                return finish(IntegrityStatus.TIMELINE_INVALID, "SEGMENT_TIMELINE_INVALID",
                              detail=f"duplicated segment at {start:.2f}s")
            seen.add(key)
            if running_end is not None and start < running_end - OVERLAP_TOLERANCE_SECONDS:
                return finish(IntegrityStatus.TIMELINE_INVALID, "SEGMENT_TIMELINE_INVALID",
                              detail=f"segment at {start:.2f}s overlaps up to {running_end:.2f}s")
            running_end = end if running_end is None else max(running_end, end)

        # 3. Engine-reported decoded length (Local Runtime).
        if engine_decoded_seconds is not None:
            diagnostics["engine_decoded_duration"] = round(float(engine_decoded_seconds), 3)
            shortfall = duration - float(engine_decoded_seconds)
            if shortfall > max(DECODED_SHORTFALL_MIN_SECONDS, duration * DECODED_SHORTFALL_RATIO):
                return finish(IntegrityStatus.INCOMPLETE, "AUDIO_DURATION_MISMATCH",
                              detail=f"engine decoded {engine_decoded_seconds:.2f}s of {duration:.2f}s")

        # 4. Gaps without transcribed text.
        speech = _speech_intervals(ordered)
        candidates: List[Tuple[str, float, float]] = []
        union = 0.0
        largest_internal = 0.0
        if speech:
            first_start = speech[0][0]
            last_end = max(end for _, end in speech)
            diagnostics["first_segment_start"] = round(first_start, 3)
            diagnostics["last_segment_end"] = round(last_end, 3)
            diagnostics["leading_gap"] = round(first_start, 3)
            if first_start >= GAP_CANDIDATE_SECONDS:
                candidates.append(("leading", 0.0, first_start))
            covered_start, covered_end = speech[0]
            for start, end in speech[1:]:
                if start > covered_end:
                    gap = start - covered_end
                    largest_internal = max(largest_internal, gap)
                    if gap >= GAP_CANDIDATE_SECONDS:
                        candidates.append(("internal", covered_end, start))
                    union += covered_end - covered_start
                    covered_start, covered_end = start, end
                else:
                    covered_end = max(covered_end, end)
            union += covered_end - covered_start
        else:
            last_end = 0.0
            diagnostics["last_segment_end"] = None
        diagnostics["largest_internal_gap"] = round(largest_internal, 3)
        diagnostics["segment_coverage"] = round(min(1.0, union / duration), 4)

        try:
            # The tail is always decoded to the real end of the file, so a
            # short header duration cannot hide an untranscribed ending.
            tail = self.analyzer.levels(source_path, last_end, None)
            tail_length = max(duration, last_end + len(tail) * FRAME_SECONDS) - last_end
            if candidates or tail_length >= GAP_CANDIDATE_SECONDS:
                threshold = self._activity_threshold(source_path, speech)
            else:
                threshold = ABSOLUTE_FLOOR_DB  # nothing long enough to judge
            diagnostics["activity_threshold_db"] = round(threshold, 1)
            findings = self._analyse_gaps(source_path, candidates, threshold)
        except AudioAnalysisUnavailable as exc:
            # Fail closed: without the tail decode even a transcript that
            # reaches the header duration is unverified (the header may be
            # short), and an unverified result is never DONE or cached.
            diagnostics["trailing_gap"] = round(max(0.0, duration - last_end), 3)
            diagnostics["voice_analysis"] = "unavailable"
            return finish(IntegrityStatus.UNVERIFIABLE, "INTEGRITY_VERIFICATION_UNAVAILABLE",
                          detail=f"voice analysis unavailable: {exc}")

        decoded_end = last_end + len(tail) * FRAME_SECONDS
        diagnostics["decoded_duration"] = round(decoded_end, 3) if tail else None
        trailing_end = max(duration, decoded_end)
        diagnostics["trailing_gap"] = round(max(0.0, trailing_end - last_end), 3)
        kind = "trailing" if speech else "whole"
        margin = int(EDGE_MARGIN_SECONDS / FRAME_SECONDS)
        tail_frames = tail[margin:]
        findings.append(GapFinding(
            kind, last_end, trailing_end,
            analysed_seconds=len(tail_frames) * FRAME_SECONDS,
            voiced_seconds=voiced_seconds(tail_frames, threshold),
        ))

        diagnostics["untranscribed_voiced_seconds"] = round(
            sum(gap.voiced_seconds for gap in findings if gap.length >= GAP_CANDIDATE_SECONDS), 2
        )
        if any(gap.missing_speech for gap in findings):
            return finish(IntegrityStatus.INCOMPLETE, "TRANSCRIPTION_INCOMPLETE", findings,
                          detail="voice-like audio in an untranscribed gap")
        return finish(IntegrityStatus.VALID, gaps=findings)

    def _activity_threshold(self, source: Path, speech: List[Tuple[float, float]]) -> float:
        """Activity threshold relative to this file's own transcribed speech."""
        if not speech:
            return ABSOLUTE_FLOOR_DB
        step = max(1, len(speech) // REFERENCE_WINDOWS)
        reference: List[float] = []
        for start, end in speech[::step][:REFERENCE_WINDOWS]:
            length = min(REFERENCE_WINDOW_SECONDS, max(1.0, end - start))
            reference += self.analyzer.levels(source, start, length)
        if not reference:
            return ABSOLUTE_FLOOR_DB
        floor = _percentile(reference, 0.10)
        level = _percentile(reference, 0.50)
        return max(ABSOLUTE_FLOOR_DB, floor + FLOOR_MARGIN_DB, level - SPEECH_SPAN_DB)

    def _analyse_gaps(self, source, candidates, threshold) -> List[GapFinding]:
        findings: List[GapFinding] = []
        if not candidates:
            return findings
        full = None
        if len(candidates) > PER_GAP_RUN_LIMIT:
            full = self.analyzer.levels(source, 0.0, None)
        for kind, start, end in candidates:
            lo = start + EDGE_MARGIN_SECONDS
            hi = max(lo, end - EDGE_MARGIN_SECONDS)
            if full is not None:
                frames = full[int(lo / FRAME_SECONDS):int(hi / FRAME_SECONDS)]
            else:
                frames = self.analyzer.levels(source, lo, hi - lo)
            findings.append(GapFinding(
                kind, start, end,
                analysed_seconds=len(frames) * FRAME_SECONDS,
                voiced_seconds=voiced_seconds(frames, threshold),
            ))
        return findings


# --------------------------------------------------------------------------
# On-disk bundles: scan / auto-skip / retry / Drive preflight.


def _stat_pair(path: Path) -> Optional[List[int]]:
    try:
        stat = path.stat()
    except OSError:
        return None
    return [stat.st_size, stat.st_mtime_ns]


def bundle_fingerprint(source_path: Path) -> Optional[dict]:
    source_path = Path(source_path)
    members = {
        "mp3": source_path,
        "txt": source_path.with_suffix(".txt"),
        "json": source_path.with_suffix(".json"),
        "srt": source_path.with_suffix(".srt"),
    }
    fingerprint = {}
    for key, path in members.items():
        pair = _stat_pair(path)
        if pair is None:
            return None
        fingerprint[key] = pair
    return fingerprint


class IntegrityCache:
    """Verdicts per source file in Sorigul runtime data (never next to the
    user's results). An entry is trusted only for an identical fingerprint
    and policy version; anything else is re-evaluated."""

    def __init__(self, root: Optional[Path] = None):
        self._root = Path(root) if root is not None else None
        self._lock = threading.Lock()
        self._memory: Dict[str, dict] = {}

    @property
    def root(self) -> Path:
        return self._root or (get_app_data_dir() / "cache" / "integrity")

    @staticmethod
    def _key(source_path: Path) -> str:
        normalized = os.path.normcase(os.path.abspath(str(source_path)))
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def get(self, source_path: Path, fingerprint: dict) -> Optional[IntegrityReport]:
        key = self._key(source_path)
        with self._lock:
            entry = self._memory.get(key)
        if entry is None:
            try:
                entry = json.loads((self.root / f"{key}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        try:
            if (entry.get("policy_version") != POLICY_VERSION
                    or entry.get("fingerprint") != fingerprint):
                return None
            report = IntegrityReport.from_dict(entry["report"])
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        if report.status == IntegrityStatus.UNVERIFIABLE and report.code != "SOURCE_CHANGED":
            return None
        with self._lock:
            self._memory[key] = entry
        return report

    def put(self, source_path: Path, fingerprint: dict, report: IntegrityReport) -> None:
        if report.status == IntegrityStatus.UNVERIFIABLE and report.code != "SOURCE_CHANGED":
            return  # transient by nature: always re-evaluate
        key = self._key(source_path)
        entry = {
            "policy_version": POLICY_VERSION,
            "fingerprint": fingerprint,
            "report": report.as_dict(),
        }
        with self._lock:
            self._memory[key] = entry
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            target = self.root / f"{key}.json"
            temporary = self.root / f".{key}.{uuid.uuid4().hex}.tmp"
            temporary.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, target)
        except OSError:
            logger.warning("Could not persist integrity verdict for %s", source_path)
            try:
                temporary.unlink(missing_ok=True)
            except (OSError, UnboundLocalError):
                pass


class BundleIntegrityChecker:
    def __init__(
        self,
        validator: Optional[TranscriptionIntegrityValidator] = None,
        cache: Optional[IntegrityCache] = None,
    ):
        self.validator = validator or TranscriptionIntegrityValidator()
        self.cache = cache or IntegrityCache()

    def check(self, source_path: Path) -> IntegrityReport:
        """Verdict for the bundle currently next to ``source_path``. The
        caller has already validated its structure."""
        from src.domain.transcription import TranscriptionResult

        source_path = Path(source_path)
        fingerprint = bundle_fingerprint(source_path)
        if fingerprint is not None:
            cached = self.cache.get(source_path, fingerprint)
            if cached is not None:
                return cached
        try:
            payload = json.loads(source_path.with_suffix(".json").read_text(encoding="utf-8"))
            result = TranscriptionResult.from_engine_payload(payload)
        except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
            return IntegrityReport(IntegrityStatus.TIMELINE_INVALID, "SEGMENT_TIMELINE_INVALID",
                                   detail=f"unreadable result: {exc}")
        report = self.validator.evaluate(source_path, result.segments)
        # Only cache against the fingerprint read before evaluation, and only
        # if the files did not change while they were evaluated.
        if fingerprint is not None and bundle_fingerprint(source_path) == fingerprint:
            self.cache.put(source_path, fingerprint, report)
        return report

    def reject_changed_source(self, source_path: Path) -> None:
        """Prevent reusing an old bundle after a verified source replacement."""
        fingerprint = bundle_fingerprint(source_path)
        if fingerprint is not None:
            report = IntegrityReport(IntegrityStatus.UNVERIFIABLE, "SOURCE_CHANGED",
                                     detail="source changed after input preparation")
            self.cache.put(source_path, fingerprint, report)

    def record(self, source_path: Path, report: IntegrityReport, payload: Optional[dict] = None) -> None:
        """Store the completion-time verdict for the bundle just committed.

        With ``payload`` (the JSON the writer committed) the verdict is
        stored only if the file on disk still holds exactly that result, so
        a change between commit and record is re-evaluated by the next scan.
        """
        source_path = Path(source_path)
        fingerprint = bundle_fingerprint(source_path)
        if fingerprint is None:
            return
        if payload is not None:
            try:
                on_disk = json.loads(source_path.with_suffix(".json").read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return
            if on_disk != payload or bundle_fingerprint(source_path) != fingerprint:
                return
        self.cache.put(source_path, fingerprint, report)


_default_lock = threading.Lock()
_default_checker: Optional[BundleIntegrityChecker] = None


def default_bundle_checker() -> BundleIntegrityChecker:
    global _default_checker
    with _default_lock:
        if _default_checker is None:
            _default_checker = BundleIntegrityChecker()
        return _default_checker


def set_default_bundle_checker(checker: Optional[BundleIntegrityChecker]) -> Optional[BundleIntegrityChecker]:
    """Replace the process-wide checker (tests); returns the previous one."""
    global _default_checker
    with _default_lock:
        previous, _default_checker = _default_checker, checker
        return previous
