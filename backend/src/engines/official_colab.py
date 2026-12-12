"""Server-injected, default-off Job boundary for the PHASE 10 pipeline.

No credentials/config from Job data, Runtime creation, OAuth or Local switch.
Only sanitized error codes and user messages cross into the existing Runner.
"""

import json
import logging
import math
from logging.handlers import RotatingFileHandler
from threading import Lock

from src.domain.transcription import (
    CancelRequested, EngineError, ErrorCategory, StopRequested, TranscriptionResult,
)
from src.services.colab_full_file_pipeline import ColabFullFilePipeline, PipelineError
from src.services.colab_jupyter_files import TransferFailure
from src.services.colab_result_normalizer import CORRECTION_KINDS, QUALITY_KINDS
from src.utils.paths import get_app_data_dir

_log_lock = Lock()


def _record_failure(report, error, event_callback):
    facts = getattr(report, "diagnostic", None) or {}
    # Copy only controller fields and validated worker enums. Remote exception
    # messages, runtime probes, request data and transcript never enter either sink.
    detail = {k: facts[k] for k in ("stage", "chunk", "condition", "line", "location", "status",
                                    "segment", "start", "end", "duration", "overshoot",
                                    # upload request facts (#296): numbers, fixed enums, one bool
                                    "request", "requests_total", "acknowledged", "elapsed_ms",
                                    "http_status", "failure", "ownership", "remote_may_exist",
                                    "reconcile", "verification",
                                    # communication step facts (#302/#303): fixed enums,
                                    # counts and booleans
                                    "step", "action", "retries", "sent", "reply", "idle") if k in facts}
    cleanup = getattr(report, "cleanup", None)
    if cleanup is not None and hasattr(cleanup, "cleanup_required"):
        detail["cleanup_required"] = bool(cleanup.cleanup_required)
    detail["code"] = getattr(report, "error_code", None) or getattr(error, "code", "PIPELINE_FAILED")
    detail.setdefault("stage", "pipeline")
    detail.setdefault("condition", detail["code"])
    detail.setdefault("chunk", None)
    if "location" not in detail:
        frame = error.__traceback__
        while frame.tb_next:
            frame = frame.tb_next
        detail["location"] = f"{frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"
    message = json.dumps(detail, sort_keys=True)
    event_callback("error", "ColabDiagnostic", message)
    _write_core_log(logging.ERROR, message)


def _write_core_log(level, message):
    try:
        with _log_lock:
            directory = get_app_data_dir() / "logs"
            directory.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(directory / "core.log", maxBytes=1024 * 1024,
                                          backupCount=3, encoding="utf-8")
            try:
                handler.emit(logging.LogRecord("core", level, "", 0, message, (), None))
            finally:
                handler.close()
    except OSError:
        pass  # The Job event still carries the same evidence.


# Pipeline diagnostics allowed through as Job events (#290): numbers and fixed
# enums only, re-serialized here so no remote text can ride along.
_NUMERIC_EVENTS = {
    "ColabTimestampCorrection": ({"chunk", "chunk_start", "total", "segment", "start", "end", "duration",
                                  "corrected_start", "corrected_end", "overshoot"}, set(CORRECTION_KINDS)),
    "ColabBoundaryCheck": ({"boundary", "prev_chunk", "prev_segment", "prev_end", "next_chunk", "next_start"},
                           {"overlap", "repeated_text"}),
    # A lost upload reply resolved by the read-only remote SHA256 check (#296).
    "ColabUploadRecovered": ({"chunk", "request", "requests_total", "acknowledged", "elapsed_ms", "http_status"},
                             {kind.value for kind in TransferFailure} | {"NONE"}),
    # Review-only quality flags; the text is unchanged (#296).
    "ColabQualityCheck": ({"chunk", "chunk_start", "segment", "start", "end", "corrected_start", "corrected_end",
                           "duration", "overshoot"}, set(QUALITY_KINDS)),
}

UPLOAD_MESSAGES = {
    "TIMEOUT": "음성 조각을 Colab으로 올리는 중 응답 시간이 초과되어 작업을 중단했습니다.",
    "CONNECTION": "음성 조각을 Colab으로 올리는 중 연결이 끊겨 작업을 중단했습니다.",
    "HTTP_STATUS": "음성 조각을 Colab으로 올리는 중 서버가 오류 응답을 보내 작업을 중단했습니다.",
}
UPLOAD_MESSAGE = "음성 조각을 Colab으로 올렸는지 확인할 수 없어 작업을 중단했습니다."


def _numeric_event(category, message):
    numbers, conditions = _NUMERIC_EVENTS[category]
    try:
        value = json.loads(message)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or set(value) != numbers | {"condition"}:
        return None
    # One fixed enum, or for corrections a comma list of distinct fixed kinds.
    parts = value["condition"].split(",") if isinstance(value["condition"], str) else [None]
    if (category == "ColabTimestampCorrection" and (len(set(parts)) != len(parts))) or not all(
            part in conditions for part in parts) or (category != "ColabTimestampCorrection" and len(parts) != 1):
        return None
    if any(type(value[k]) not in (int, float) or not math.isfinite(value[k]) for k in numbers):
        return None
    return json.dumps(value, sort_keys=True)


class OfficialColabEngineError(EngineError):
    def __init__(self, kind, message, *, category=ErrorCategory.RUNTIME, fatal=True,
                 cleanup_required=False, local_selection_possible=False):
        if local_selection_possible:
            message += " PC 전사를 선택할 수 있습니다."
        super().__init__("OFFICIAL_COLAB_" + kind, category, message, fatal=fatal)
        self.cleanup_required = cleanup_required
        self.local_selection_possible = local_selection_possible
        self.local_fallback_allowed = local_selection_possible


def disabled_error():
    return OfficialColabEngineError("DISABLED", "이 전사 방식은 현재 사용할 수 없습니다.",
                                    category=ErrorCategory.CONFIGURATION)


PREPARATION_SHARE = 0.20
PREPARATION_PROGRESS = {
    "CHECKING": 0.02, "INSTALL_REQUIRED": 0.03, "INSTALLING": 0.05,
    "MODEL_DOWNLOAD_REQUIRED": 0.08, "DOWNLOADING": 0.10, "VERIFYING": 0.15,
    "READY": PREPARATION_SHARE,
}


class OfficialColabJobEngine:
    def __init__(self, ownership, cache, *, pipeline_factory=ColabFullFilePipeline, offline_account=None):
        try:
            self._pipeline = pipeline_factory(ownership, cache)
        except Exception:
            raise OfficialColabEngineError("CONFIG_INVALID", "전사 환경 설정을 확인해 주세요.",
                                            category=ErrorCategory.CONFIGURATION) from None
        self._blocked = False
        # Set only for a launch that created no Runtime (#290): every chunk then
        # comes from the verified cache or a stored raw GPU response.
        self._offline_account = offline_account

    def offline_ready(self, source_path):
        ready = getattr(self._pipeline, "offline_ready", None)
        try:
            return bool(self._offline_account) and callable(ready) and ready(
                source_path, self._offline_account) is True
        except Exception:
            return False

    def output_committed(self, source_path):
        """The caller committed and verified this file's output bundle; only
        now may the chunk cache and raw responses go."""
        release = getattr(self._pipeline, "release_cache", None)
        try:
            return callable(release) and release(source_path) is True
        except Exception:
            return False

    def output_rejected(self, source_path):
        """The completed run's merged result failed transcription-integrity
        verification. Chunks that built it are not a valid recovery cache:
        drop them so a Retry transcribes the file again (P0 2026-12-12)."""
        return self.output_committed(source_path)

    @staticmethod
    def _normalize(error, report):
        signals = set(report.signals) if report is not None else set()
        cleanup = bool(report and report.cleanup.cleanup_required)
        if getattr(error, "code", None) == "FFMPEG_PROCESS_CLEANUP_FAILED":
            cleanup = True
        local = bool(report and report.local_selection_possible) and not cleanup
        code = getattr(error, "code", None)
        code = getattr(code, "value", code)
        stage = (report.diagnostic or {}).get("stage") if report is not None and getattr(report, "diagnostic", None) else None
        if (cleanup and report is not None and report.cleanup.runtime_files_only
                and report.error_code not in (None, "CLEANUP_REQUIRED")):
            # The only residue is temp files on this launch's owned Runtime, which
            # close_session deletes; the runner reports that deletion separately
            # (REMOTE_CLEANUP_UNCONFIRMED_MESSAGE) and the ownership store gates
            # the next launch. Show the failure that actually stopped the run (#296).
            cleanup, code = False, report.error_code
            signals.discard("CLEANUP_REQUIRED")
        if cleanup or code == "CLEANUP_REQUIRED" or "CLEANUP_REQUIRED" in signals:
            return OfficialColabEngineError(
                "CLEANUP_REQUIRED", "원격 작업 정리가 확인되지 않았습니다. 앱이 정리를 자동으로 다시 확인합니다.",
                cleanup_required=True)
        if code == "RUNTIME_REQUIRED":
            return OfficialColabEngineError(
                "RUNTIME_REQUIRED", "저장된 전사 원본만으로 처리할 수 없게 되어 중단했습니다. 작업을 다시 시작해 주세요.",
                fatal=False)
        if code in ("PRIOR_EXECUTION_UNRESOLVED", "PRIOR_EXECUTION_STATE_INVALID"):
            return OfficialColabEngineError(
                "PRIOR_EXECUTION_UNRESOLVED",
                "이 파일의 이전 Colab 작업 정리를 확인하고 있습니다. 잠시 후 다시 시도해 주세요.",
                local_selection_possible=local)
        facts = (report.diagnostic or {}) if stage == "upload" else {}
        # Upload request facts carry no "step"; an account/runtime check that
        # failed before an upload (#303) keeps its own message below.
        failure = facts.get("failure") if "step" not in facts else None
        if failure not in (None, "NONE") and not signals & {"AUTH_ACCESS_REQUIRED", "POLICY_USAGE_LIMIT"}:
            # Only a failed upload request (_upload_diagnostic) reaches here; other
            # upload-stage errors (local file change, ownership) keep their branch.
            if failure == "HTTP_STATUS" and not (type(facts.get("http_status")) is int
                                                 and facts["http_status"] >= 400):
                failure = None  # e.g. a 200 "saved over an existing file" conflict
            return OfficialColabEngineError(
                "UPLOAD_FAILED", UPLOAD_MESSAGES.get(failure, UPLOAD_MESSAGE) + " 완료된 조각은 보관되어 있습니다.",
                category=ErrorCategory.NETWORK)
        if "REMOTE_STATE_UNCERTAIN" in signals:
            return OfficialColabEngineError("STATE_UNCERTAIN", "원격 작업 상태를 확인할 수 없어 작업을 중단했습니다.")
        if "AUTH_ACCESS_REQUIRED" in signals:
            return OfficialColabEngineError("AUTH_REQUIRED", "계정과 접근 권한을 확인해 주세요.",
                                            category=ErrorCategory.AUTHENTICATION, local_selection_possible=local)
        if "POLICY_USAGE_LIMIT" in signals:
            return OfficialColabEngineError("LIMITED", "이용 정책 또는 사용량 제한으로 작업을 중단했습니다.",
                                            local_selection_possible=local)
        if "MODEL_PREPARATION_REQUIRED" in signals:
            return OfficialColabEngineError("PREPARATION_REQUIRED", "전사 환경 준비가 필요합니다.",
                                            category=ErrorCategory.CONFIGURATION, local_selection_possible=local)
        if "FREE_RESOURCE_UNAVAILABLE" in signals:
            return OfficialColabEngineError("RESOURCE_UNAVAILABLE", "무료 전사 자원을 사용할 수 없습니다.",
                                            local_selection_possible=local)
        if code in {"CACHE_MANIFEST_INVALID", "CACHE_MANIFEST_TOO_LARGE"}:
            return OfficialColabEngineError(code, "기존 청크 캐시를 읽을 수 없어 복구를 위해 작업을 중단했습니다.")
        if code == "RESULT_DOWNLOAD_FAILED":
            return OfficialColabEngineError(code, "생성된 전사 결과 파일을 내려받지 못했습니다.",
                                            category=ErrorCategory.NETWORK, local_selection_possible=local)
        if code in {"RESULT_INVALID", "CHUNK_RESULT_INVALID"}:
            condition = (getattr(report, "diagnostic", None) or {}).get("condition")
            messages = {
                "end_beyond_duration": "전사 구간이 실제 음성 길이를 초과했습니다.",
                "timestamp_reversed": "전사 구간의 시간 순서가 뒤바뀌었습니다.",
                "interval_invalid": "전사 구간의 시작 또는 길이가 유효하지 않습니다.",
                "duration_invalid": "전사 결과에 기록된 음성 길이가 유효하지 않습니다.",
                "timestamp_invalid": "전사 구간의 시간 값을 읽을 수 없습니다.",
                "payload_mismatch": "전사 본문과 구간별 텍스트가 일치하지 않습니다.",
                "empty_text": "전사 구간의 텍스트가 비어 있습니다.",
                "repetition_suspected": "전사 결과에서 과도한 문구 반복이 감지되었습니다.",
                "text_limit": "전사 텍스트가 처리 가능한 크기를 초과했습니다.",
                "rows_limit": "전사 구간 수가 한도를 초과했습니다.",
                "envelope_limit": "전사 결과 파일이 크기 한도를 초과했습니다.",
                "start_beyond_duration": "전사 구간의 시작 시각이 실제 음성 길이를 크게 벗어났습니다.",
                "decoded_duration_mismatch": "조각의 실제 음성 길이가 분할 계획과 다릅니다.",
            }
            message = messages.get(condition, "전사 결과 파일의 검증에 실패했습니다.")
            if stage in ("normalization", "raw_recovery"):
                message += " GPU 전사 원본은 보관되어 있습니다."
            return OfficialColabEngineError(code, message, local_selection_possible=local)
        if "NETWORK_ERROR" in signals:
            return OfficialColabEngineError("NETWORK_ERROR", "전사 연결을 확인해 주세요.",
                                            category=ErrorCategory.NETWORK, local_selection_possible=local)
        input_codes = {"SOURCE_INVALID", "SOURCE_CHANGED", "SOURCE_OR_CHUNKS_CHANGED", "CHUNK_CHANGED",
                       "LOCAL_FILE_INVALID", "LOCAL_FILE_CHANGED", "AUDIO_EMPTY", "AUDIO_SPLIT_FAILED",
                       "AUDIO_SPLIT_TIMEOUT", "CHUNK_PLAN_INVALID"}
        if "INPUT_INVALID" in signals or getattr(error, "code", None) in input_codes:
            return OfficialColabEngineError("INPUT_INVALID", "이 MP3 파일을 처리할 수 없습니다.",
                                            category=ErrorCategory.INPUT, fatal=False,
                                            local_selection_possible=local)
        if stage == "audio_decode":
            return OfficialColabEngineError("AUDIO_DECODE_FAILED",
                                            "Colab에서 이 MP3를 읽지 못했습니다. 파일이 손상되지 않았는지 확인해 주세요.",
                                            local_selection_possible=local)
        if stage == "model_init" or code == "MODEL_LOAD_FAILED":
            return OfficialColabEngineError("MODEL_LOAD_FAILED", "Colab에서 전사 모델을 불러오지 못했습니다.",
                                            local_selection_possible=local)
        if code in {"CUDA_FAILED", "GPU_UNAVAILABLE"}:
            return OfficialColabEngineError("DEVICE_FAILED", "Colab GPU에서 전사하지 못했습니다.",
                                            local_selection_possible=local)
        return OfficialColabEngineError("FAILED", "전사 작업을 안전하게 완료하지 못했습니다.",
                                        local_selection_possible=local)

    def transcribe(self, source_path, token, event_callback, progress_callback):
        if self._blocked:
            raise OfficialColabEngineError("SESSION_BLOCKED", "이전 원격 작업 상태를 먼저 확인해 주세요.")

        # Stage progress (#60): environment preparation fills 0-20 %, decoded
        # chunks 20-95 %. Never decreases; 100 % stays with the Writer.
        shown = {"value": 0.0}

        def report_progress(value):
            if value > shown["value"]:
                shown["value"] = value
                progress_callback(round(value, 4))

        def progress(value):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                      or not 0 <= value <= 1):
                raise OfficialColabEngineError("RESULT_INVALID", "전사 진행 상태를 확인할 수 없습니다.")
            # Decode completion is not output-bundle completion. No invented ETA
            # or 100% before the existing Writer verifies/promotes all outputs.
            if value is None or value == 1:
                progress_callback(None)
            elif value == 0:
                progress_callback(shown["value"])
            else:
                report_progress(PREPARATION_SHARE + (0.95 - PREPARATION_SHARE) * value)

        def event(level, category, message):
            from src.services.colab_model_provisioner import MESSAGES
            if isinstance(category, str) and category.startswith("ColabProvisioning:"):
                state = category.partition(":")[2]
                if state in MESSAGES and message == MESSAGES[state]:
                    event_callback("info", category, MESSAGES[state])
                    if state in PREPARATION_PROGRESS:
                        report_progress(PREPARATION_PROGRESS[state])
                    return
            if category in _NUMERIC_EVENTS:
                clean = _numeric_event(category, message)
                if clean is not None:
                    event_callback("warning", category, clean)
                    _write_core_log(logging.WARNING, category + " " + clean)
                    return
            # Do not let arbitrary remote content become a Job event/log.
            event_callback("info", "Colab", "전사 작업을 진행하고 있습니다.")

        try:
            token.raise_if_requested()
            offline = {"offline_account": self._offline_account} if self._offline_account else {}
            result = self._pipeline.transcribe(source_path, token, event, progress, **offline)
            report = self._pipeline.last_report
            # Residue limited to temp files on the owned Runtime is removed by
            # close_session (Runtime delete); the ownership store gates the next launch.
            deferred = (report is not None and report.cleanup.runtime_files_only
                        and "REMOTE_FILES_PENDING_RUNTIME_DELETE" in report.signals)
            if (report is None or report.status != "COMPLETED"
                    or (report.cleanup.cleanup_required and not deferred)
                    or not isinstance(result, TranscriptionResult)):
                raise PipelineError("RESULT_NOT_CONFIRMED")
            token.raise_if_requested()
            validated = TranscriptionResult.from_engine_payload({
                "text": result.text, "language": result.language,
                "segments": [{"start": s.start, "end": s.end, "text": s.text} for s in result.segments],
            })
            validated.metadata["colab_recovery_cache_used"] = result.metadata.get("colab_recovery_cache_used") is True
            if result.silence_proof is not None:
                if result.silence_proof["scope"] != "file":
                    raise PipelineError("RESULT_NOT_CONFIRMED")
                validated._set_verified_silence(result.silence_proof)
            return validated
        except (StopRequested, CancelRequested):
            raise
        except Exception as exc:
            _record_failure(self._pipeline.last_report, exc, event_callback)
            normalized = self._normalize(exc, self._pipeline.last_report)
            self._blocked = normalized.fatal
            raise normalized from None
