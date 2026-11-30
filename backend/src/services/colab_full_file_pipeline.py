"""Explicit full-file pipeline. No Job/UI/Drive/Output Writer or live setup.

An existing RuntimeOwnership (the PHASE 04 ownership service) lends its active
Runtime/lease. Its ColabRuntimeClient must already have GoogleAccountVerifier
configured. This controller never creates/deletes a Runtime. An optional trusted
server provisioning authorizer enables fixed remote package/model preparation.
Only the kernel, uploads and splitter temporaries created here are cleaned.
"""

import hashlib
import json
import math
import re
import threading
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from src.domain.transcription import (
    CancelRequested, CancellationToken, EngineError, ErrorCategory, StopRequested,
    SILENCE_MARKER, TranscriptionResult, validate_silence_marker,
)
from src.engines.colab import CHUNK_SECONDS, ColabRecoveryCache, DirectColabEngine, FFmpegAudioSplitter
from src.services.colab_inference_worker import MAX_RESULT_BYTES, MODEL_REVISION, PACKAGES
from src.services.colab_result_normalizer import (
    TIMESTAMP_SLACK, ResultViolation, check_duration, check_normalized, check_raw_payload, check_size,
    normalize_rows, quality_findings,
)
from src.services.colab_jupyter_client import _connect_ws, _http_request
from src.services.colab_jupyter_files import (
    ColabJupyterFileTransfer, RemoteOwnership, TransferCode, TransferError, TransferStatus,
)
from src.services.colab_jupyter_inference import ColabJupyterInference, InferenceCode, InferenceError, _loads
from src.services.colab_runtime_client import RuntimeClientError, RuntimeErrorCode
from src.services.colab_runtime_ownership import OwnershipState, OwnershipStore, RuntimeOwnership, _no_links





@dataclass(frozen=True)
class PipelineCleanup:
    inference: object = None
    uploads: object = None
    splitter_failed: bool = False
    cache_failed: bool = False
    inference_failed: bool = False
    uploads_failed: bool = False
    lease_failed: bool = False
    checkpoint_failed: bool = False

    @property
    def cleanup_required(self):
        return (self.splitter_failed or self.cache_failed or self.inference_failed or self.uploads_failed
                or self.lease_failed or self.checkpoint_failed
                or bool(self.inference and self.inference.cleanup_required)
                or bool(self.uploads and self.uploads.cleanup_required))

    @property
    def runtime_files_only(self):
        """True when the only residue is owned temp files on the owned Runtime.

        Local work (splitter, cache, lease, checkpoint) and the kernel are clean,
        so deleting that Runtime (close_session, tracked by the ownership store)
        removes everything left. Anything else stays a hard CLEANUP_REQUIRED.
        """
        if (not self.cleanup_required or self.splitter_failed or self.cache_failed
                or self.inference_failed or self.uploads_failed or self.lease_failed
                or self.checkpoint_failed):
            return False
        # Upload cleanup is files-only by contract (CleanupReport), so any
        # upload residue is files on the owned Runtime.
        inference = self.inference
        return not (inference is not None and inference.cleanup_required and (
            inference.error_code is not InferenceCode.FILE_CLEANUP_FAILED
            or inference.kernel.cleanup_required))


@dataclass(frozen=True)
class PipelineReport:
    status: str
    error_code: str | None
    signals: tuple
    completed_indices: tuple
    cache_used: bool
    cleanup: PipelineCleanup
    diagnostic: dict | None = None  # sanitized remote failure facts, never transcript
    runtime_borrowed: bool = True  # ownership service, not this pipeline, owns Runtime deletion

    @property
    def local_selection_possible(self):
        return (self.status == "FAILED" and not self.cleanup.cleanup_required
                and "REMOTE_STATE_UNCERTAIN" not in self.signals)


class PipelineError(EngineError):
    def __init__(self, code, signal="COLAB_UNAVAILABLE", *, report=None):
        super().__init__(code, ErrorCategory.RUNTIME, "Colab 전사를 완료하지 못했습니다.")
        self.signal, self.report = signal, report
        self.local_fallback_allowed = bool(report and report.local_selection_possible)


def checkpoint_path(cache_root, source):
    """The per-file attempt checkpoint for a resolved source path."""
    identity = hashlib.sha256(str(source).casefold().encode("utf-8")).hexdigest()
    return Path(cache_root) / ".pipeline-locks" / identity / "attempt.json"


class _BoundRuntime:
    """Account/record/Runtime checks remain inside the existing store transaction.

    RuntimeClient emits its durable checkpoint during GET; using its owning
    service's transaction preserves the PHASE 04 CAS contract without changes.
    """
    def __init__(self, owner):
        self.owner = owner
        self.identity = None
        self.connection = None
        # HTTP holders of the proxy token. runtimes.get reissues it, so every
        # fresh read is pushed to them; open WebSockets are left untouched.
        self.listeners = []

    def get_owned_runtime(self):
        owner = self.owner
        with owner.store.transaction():
            if owner._record is None or owner._lease is None:
                raise PipelineError("RUNTIME_NOT_OWNED", "AUTH_ACCESS_REQUIRED")
            record = owner.store._read(owner.store._path(owner._record.execution_id))
            identity = (record.execution_id, record.runtime_name, record.account_binding)
            if (record.state is not OwnershipState.ACTIVE_OWNED
                    or owner.client.verified_account_binding() != record.account_binding
                    or self.identity is not None and identity != self.identity):
                raise PipelineError("RUNTIME_BINDING_CHANGED", "AUTH_ACCESS_REQUIRED")
            runtime = owner.client.get_owned_runtime()
            if runtime.name != record.runtime_name:
                raise PipelineError("RUNTIME_BINDING_CHANGED", "AUTH_ACCESS_REQUIRED")
            info = runtime.connection_info
            # runtimes.get reissues the short-lived proxy token; only the
            # authenticated URL (with name/account above) is runtime identity.
            connection = info.url
            if self.connection is not None and connection != self.connection:
                raise PipelineError("RUNTIME_BINDING_CHANGED", "AUTH_ACCESS_REQUIRED")
            self.identity, self.connection = identity, connection
            for listener in self.listeners:
                listener(info)
            return runtime


def _same_text(a, b):
    return " ".join(a.split()) == " ".join(b.split()) != ""


def boundary_findings(chunks, completed):
    """Audit every split boundary of a fully decoded file; never edits rows.

    Splits are hard cuts (no audio overlap), so a row reaching past the next
    chunk's first row, or the same text on both sides, indicates a decoding
    artifact worth a diagnostic. Numbers and enums only (no transcript text).
    """
    ordered = sorted(chunks, key=lambda item: item.index)
    findings = []
    for before, after in zip(ordered, ordered[1:]):
        left, right = completed[before.index].segments, completed[after.index].segments
        if not left or not right:
            continue
        prev_end = before.start_seconds + left[-1].end
        next_start = after.start_seconds + right[0].start
        base = {"boundary": after.start_seconds, "prev_chunk": before.index,
                "prev_segment": len(left) - 1, "prev_end": round(prev_end, 3),
                "next_chunk": after.index, "next_start": round(next_start, 3)}
        if prev_end > next_start + TIMESTAMP_SLACK:
            findings.append({**base, "condition": "overlap"})
        if _same_text(left[-1].text, right[0].text):
            findings.append({**base, "condition": "repeated_text"})
    return findings


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class ColabFullFilePipeline:
    def __init__(self, ownership: RuntimeOwnership, cache: ColabRecoveryCache, *,
                 splitter=None, http_request=_http_request, ws_connect=_connect_ws,
                 transfer_factory=ColabJupyterFileTransfer, inference_factory=ColabJupyterInference,
                 provisioning_authorizer=None, provisioning_event=lambda event: None):
        self.ownership, self.cache = ownership, cache
        self.splitter = splitter if splitter is not None else FFmpegAudioSplitter()
        self._http, self._ws = http_request, ws_connect
        self._transfer_factory, self._inference_factory = transfer_factory, inference_factory
        self._lock = threading.Lock()
        self.last_report = None
        self._provisioning_authorizer = provisioning_authorizer
        self._provisioning_event = provisioning_event
        self.provisioning_report = None

    @staticmethod
    def _checkpoint(path, execution_id, status):
        _no_links(path, must_exist=False)
        temporary = path.with_name("." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                json.dump(dict(version=1, execution_id=execution_id, status=status), handle)
                handle.flush()
                import os
                os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _check_prior(path):
        if ColabFullFilePipeline._prior_status(path) in {"ACTIVE", "STATE_UNCERTAIN", "CLEANUP_REQUIRED"}:
            raise PipelineError("PRIOR_EXECUTION_UNRESOLVED", "REMOTE_STATE_UNCERTAIN")

    @staticmethod
    def _prior_status(path):
        _no_links(path, must_exist=False)
        if not path.exists():
            return None
        try:
            with path.open("rb") as handle:
                raw = handle.read(2049)
            if len(raw) > 2048:
                raise ValueError
            value = _loads(raw)
            if (not isinstance(value, dict) or set(value) != {"version", "execution_id", "status"}
                    or type(value["version"]) is not int or value["version"] != 1
                    or not isinstance(value["execution_id"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", value["execution_id"])
                    or value["status"] not in {"ACTIVE", "STATE_UNCERTAIN", "CLEANUP_REQUIRED",
                                               "FAILED", "STOPPED", "CANCELLED", "COMPLETED"}):
                raise ValueError
        except (ValueError, TypeError):
            raise PipelineError("PRIOR_EXECUTION_STATE_INVALID", "REMOTE_STATE_UNCERTAIN") from None
        return value["status"]

    @staticmethod
    def _signature(source_sha256, proof, account):
        return "official-jupyter-v1:" + hashlib.sha256(json.dumps({
            "source_sha256": source_sha256, "chunks": proof, "packages": PACKAGES,
            "revision": MODEL_REVISION, "account": account,
            "decoding": ["ko", "transcribe", 0, 5, 5, 1.0, False],
        }, sort_keys=True).encode()).hexdigest()

    def _lock_paths(self, source):
        path = checkpoint_path(self.cache.root, source)
        return path.parent, path

    # --- raw responses (#290) ------------------------------------------------
    # The client-verified worker response is stored before any policy runs, so
    # a later policy or output failure never costs the GPU decode. Bound to the
    # source fingerprint + engine signature, the chunk index and its input hash.
    RAW_KEYS = {"version", "fingerprint", "index", "input_sha256", "chunk_start", "planned_duration",
                "duration_seconds", "silence", "payload"}
    RAW_BYTES = MAX_RESULT_BYTES + 64 * 1024

    def _raw_path(self, source, index):
        return self.cache._file_dir(source) / "raw" / f"{index:05d}.json"

    def _save_raw(self, source, signature, chunk, proof_entry, raw):
        import os
        file_dir = self.cache._file_dir(source)
        _no_links(file_dir, must_exist=False)
        directory = file_dir / "raw"
        directory.mkdir(parents=True, exist_ok=True)
        _no_links(directory)
        record = {"version": 1, "fingerprint": self.cache.source_fingerprint(source, signature),
                  "index": chunk.index, "input_sha256": proof_entry[3], "chunk_start": chunk.start_seconds,
                  "planned_duration": chunk.duration_seconds, "duration_seconds": raw["duration_seconds"],
                  "silence": raw["silence"], "payload": raw["payload"]}
        path = self._raw_path(source, chunk.index)
        temporary = directory / ("." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def _load_raw(self, source, signature, chunk, proof_entry):
        """A stored raw response for exactly this chunk, or None. Never deletes."""
        path = self._raw_path(source, chunk.index)
        try:
            _no_links(path, must_exist=False)
            if not path.exists():
                return None
            with path.open("rb") as handle:
                data = handle.read(self.RAW_BYTES + 1)
            if len(data) > self.RAW_BYTES:
                return None
            value = _loads(data.decode("utf-8"))
            if (not isinstance(value, dict) or set(value) != self.RAW_KEYS or value["version"] != 1
                    or value["fingerprint"] != self.cache.source_fingerprint(source, signature)
                    or value["index"] != chunk.index or value["input_sha256"] != proof_entry[3]
                    or value["chunk_start"] != chunk.start_seconds
                    or value["planned_duration"] != chunk.duration_seconds
                    or type(value["silence"]) is not bool):
                return None
            check_duration(value["duration_seconds"])
            check_raw_payload(value["payload"])
            if value["payload"]["language"] != "ko" or value["silence"] != (not value["payload"]["segments"]):
                return None
            return {k: value[k] for k in ("duration_seconds", "silence", "payload")}
        except (OSError, ValueError, TypeError, KeyError, UnicodeDecodeError, PipelineError):
            return None

    MAX_CORRECTION_EVENTS = 32  # per chunk; a logging bound, never a failure

    def _accept_raw(self, raw, chunk, proof_entry, event_callback):
        """Raw response -> validated chunk result, via the single local policy."""
        duration, payload = raw["duration_seconds"], raw["payload"]
        check_duration(duration)
        rows, corrections = normalize_rows(payload["segments"], duration)
        for item in corrections[:self.MAX_CORRECTION_EVENTS]:
            event_callback("warning", "ColabTimestampCorrection", json.dumps({
                "chunk": chunk.index, "chunk_start": chunk.start_seconds, "total": len(corrections),
                "condition": ",".join(item["kinds"]),
                **{k: item[k] for k in ("segment", "start", "end", "corrected_start", "corrected_end", "duration", "overshoot")},
            }, sort_keys=True))
        for finding in quality_findings(corrections)[:self.MAX_CORRECTION_EVENTS]:
            event_callback("warning", "ColabQualityCheck", json.dumps(
                {"chunk": chunk.index, "chunk_start": chunk.start_seconds, **finding}, sort_keys=True))
        if not rows and not raw["silence"]:
            raise ResultViolation("empty_text")
        text = "".join(row["text"] for row in rows)
        check_size(rows, len(text.encode("utf-8")), complete=True)
        result = TranscriptionResult.from_engine_payload({"text": text, "language": payload["language"],
                                                          "segments": rows})
        result.metadata["duration_seconds"] = duration
        if raw["silence"]:
            result._set_verified_silence(dict(
                version=1, scope="chunk", engine="official_colab", model_revision=MODEL_REVISION,
                status="verified", duration_seconds=duration, index=chunk.index, input_sha256=proof_entry[3]))
        return self._validate_result(result, chunk)

    @staticmethod
    def _upload_facts(record):
        """Numbers of the failed request (#296). 0 means "none": no request
        failed, or no HTTP reply arrived."""
        return {"request": record.failed_request or 0, "requests_total": record.chunks_total,
                "acknowledged": record.chunks_acknowledged, "elapsed_ms": record.request_elapsed_ms or 0,
                "http_status": record.http_status or 0,
                "condition": record.failure.value if record.failure is not None else "NONE"}

    def _upload_diagnostic(self, record):
        facts = self._upload_facts(record)
        return {**{k: v for k, v in facts.items() if k != "condition"},
                "failure": facts["condition"], "condition": (record.error_code or TransferCode.NOT_OWNED).value,
                "ownership": record.ownership.value, "remote_may_exist": record.remote_may_exist,
                "reconcile": ("VERIFIED" if record.status is TransferStatus.VERIFIED else "UNVERIFIED")
                if record.reconciled else "NOT_ATTEMPTED",
                "verification": record.verification_error.value if record.verification_error else "NONE"}

    def release_cache(self, source_path):
        """Drop this file's chunk cache and raw responses. Only for the caller
        that has committed and verified the output bundle of a COMPLETED run."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            source = Path(source_path).resolve(strict=True)
            if self._prior_status(self._lock_paths(source)[1]) != "COMPLETED":
                return False
            self.cache.clear(source)
            return not self.cache._file_dir(source).exists()
        except Exception:
            return False
        finally:
            self._lock.release()

    def offline_ready(self, source_path, account_binding):
        """Read-only: True when every chunk is in the verified cache or has a
        stored raw response, so this file needs no Runtime. Never mutates."""
        if not isinstance(account_binding, str) or not account_binding:
            return False
        if not self._lock.acquire(blocking=False):
            return False
        split = False
        try:
            source = Path(source_path).resolve(strict=True)
            if not source.is_file() or source.suffix.lower() != ".mp3" or source.stat().st_size <= 0:
                return False
            if self._prior_status(self._lock_paths(source)[1]) in {"ACTIVE", "STATE_UNCERTAIN", "CLEANUP_REQUIRED"}:
                return False
            file_dir = self.cache._file_dir(source)
            if not (file_dir / "manifest.json").exists() and not (file_dir / "raw").exists():
                return False
            fingerprint = _sha256(source)
            split = True
            chunks = self.splitter.split(source, CHUNK_SECONDS, CancellationToken())
            proof = self._plan(chunks, source)
            signature = self._signature(fingerprint, proof, account_binding)
            completed = self._load_cache(source, signature, chunks, proof)
            return all(chunk.index in completed
                       or self._load_raw(source, signature, chunk, proof[chunk.index]) is not None
                       for chunk in chunks)
        except Exception:
            return False
        finally:
            try:
                if split:
                    self.splitter.cleanup()
            except Exception:
                pass
            self._lock.release()

    @staticmethod
    def _plan(chunks, source):
        if not chunks or len(chunks) > 100000:
            raise PipelineError("CHUNK_PLAN_INVALID", "INPUT_INVALID")
        paths, proof = set(), []
        for position, chunk in enumerate(chunks):
            path = Path(chunk.path).resolve(strict=True)
            if (type(chunk.index) is not int or chunk.index != position
                    or type(chunk.start_seconds) not in (int, float)
                    or type(chunk.duration_seconds) not in (int, float)
                    or not math.isfinite(chunk.start_seconds)
                    or not math.isfinite(chunk.duration_seconds)
                    or not math.isclose(chunk.start_seconds, position * CHUNK_SECONDS, abs_tol=1e-6)
                    or not 0 < chunk.duration_seconds <= CHUNK_SECONDS
                    or (position < len(chunks) - 1 and chunk.duration_seconds != CHUNK_SECONDS)
                    or path == source or path in paths or path.suffix.lower() != ".mp3"):
                raise PipelineError("CHUNK_PLAN_INVALID", "INPUT_INVALID")
            paths.add(path)
            proof.append((chunk.index, chunk.start_seconds, chunk.duration_seconds, _sha256(path)))
        return proof

    @staticmethod
    def _validate_result(result, chunk, *, cached=False):
        if (not isinstance(result, TranscriptionResult) or result.language not in ((None, "ko") if cached else ("ko",))
                or result.text != "".join(s.text for s in result.segments)):
            raise ResultViolation("payload_mismatch")
        duration = result.metadata.get("duration_seconds")
        expected = chunk.measured_tail_seconds or chunk.duration_seconds
        legacy = cached and duration is None
        if legacy:
            duration = expected
        else:
            check_duration(duration)
            if not expected - TIMESTAMP_SLACK <= duration <= expected + TIMESTAMP_SLACK:
                raise ResultViolation("decoded_duration_mismatch")
        rows = []
        for segment in result.segments:
            if not segment.text.strip() or segment.metadata:
                raise ResultViolation("empty_text")
            if legacy:
                if not 0 <= segment.start <= segment.end <= duration + 0.1:
                    raise ResultViolation("interval_invalid")
                end = segment.end
            else:
                end = check_normalized(segment.start, segment.end, rows[-1] if rows else None, duration)
            rows.append({"start": segment.start, "end": end, "text": segment.text})
        check_size(rows, len(result.text.encode("utf-8")), complete=not cached)
        validated = TranscriptionResult.from_engine_payload({"text": result.text, "language": "ko", "segments": rows})
        if not legacy:
            validated.metadata["duration_seconds"] = duration
        if result.text == "" and result.segments == []:
            marker = result.silence_proof
            validate_silence_marker(marker, "chunk")
            if (marker["index"] != chunk.index or marker["model_revision"] != MODEL_REVISION
                    or (marker["duration_seconds"] > duration + 0.1 if legacy else marker["duration_seconds"] != duration)):
                raise PipelineError("CHUNK_RESULT_INVALID", "RESULT_INVALID")
            validated._set_verified_silence(marker)
        elif result.silence_proof is not None:
            raise PipelineError("CHUNK_RESULT_INVALID", "RESULT_INVALID")
        return validated

    def _load_cache(self, source, signature, chunks, proof):
        directory = self.cache._file_dir(source)
        _no_links(directory, must_exist=False)
        path = directory / "manifest.json"
        if not path.exists():
            return {}
        _no_links(path)
        try:
            # Include JSON indentation in the on-disk budget for multi-chunk lectures.
            limit = max(8 * 1024 * 1024, min(128 * 1024 * 1024, len(chunks) * MAX_RESULT_BYTES))
            with path.open("rb") as handle:
                raw = handle.read(limit + 1)
            if len(raw) > limit:
                raise PipelineError("CACHE_MANIFEST_TOO_LARGE")
            manifest = _loads(raw)
            if (not isinstance(manifest, dict) or set(manifest) != {"fingerprint", "completed"}
                    or not isinstance(manifest["completed"], dict)):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise PipelineError("CACHE_MANIFEST_INVALID") from None
        if manifest["fingerprint"] != self.cache.source_fingerprint(source, signature):
            return {}
        loaded = {}
        for key, payload in manifest["completed"].items():
            try:
                if not re.fullmatch(r"0|[1-9][0-9]*", key) or int(key) >= len(chunks):
                    continue
                index = int(key)
                if not isinstance(payload, dict) or set(payload) - {"text", "segments", SILENCE_MARKER, "duration_seconds"}:
                    continue
                if not all(isinstance(row, dict) and set(row) == {"start", "end", "text"}
                           for row in payload["segments"]):
                    continue
                if any(type(row[k]) not in (int, float) for row in payload["segments"] for k in ("start", "end")):
                    continue
                result = TranscriptionResult.from_engine_payload(payload)
                if SILENCE_MARKER in payload:
                    marker = payload[SILENCE_MARKER]
                    validate_silence_marker(marker, "chunk")
                    if marker["input_sha256"] != proof[index][3]:
                        continue
                    result._set_verified_silence(marker)
                loaded[index] = self._validate_result(result, chunks[index], cached=True)
            except (ValueError, TypeError, KeyError, PipelineError):
                continue
        return loaded

    @staticmethod
    def _signal(error):
        code = error.code
        if isinstance(error, PipelineError):
            return error.signal
        if code in (InferenceCode.MODEL_INSTALL_REQUIRED, InferenceCode.MODEL_LOAD_FAILED,
                    InferenceCode.PROVISIONING_NOT_APPROVED, InferenceCode.PYTHON_UNSUPPORTED,
                    InferenceCode.PACKAGE_INSTALL_FAILED, InferenceCode.PACKAGE_VERSION_MISMATCH,
                    InferenceCode.PACKAGE_IMPORT_FAILED, InferenceCode.MODEL_DOWNLOAD_FAILED,
                    InferenceCode.MODEL_REVISION_MISMATCH, InferenceCode.MODEL_CACHE_INCOMPLETE):
            return "MODEL_PREPARATION_REQUIRED"
        if code in (RuntimeErrorCode.AUTH_EXPIRED, RuntimeErrorCode.ACCESS_DENIED,
                    RuntimeErrorCode.NOT_OWNED, RuntimeErrorCode.PRECONDITION_UNVERIFIED,
                    TransferCode.AUTH_REJECTED, TransferCode.TOKEN_REFRESH_REQUIRED, InferenceCode.AUTH_REJECTED):
            return "AUTH_ACCESS_REQUIRED"
        if code is RuntimeErrorCode.FREE_GPU_UNAVAILABLE:
            return "FREE_RESOURCE_UNAVAILABLE"
        if code in (RuntimeErrorCode.USAGE_LIMIT, RuntimeErrorCode.SERVICE_RESTRICTED,
                    TransferCode.POLICY_REJECTED, TransferCode.RATE_LIMITED):
            return "POLICY_USAGE_LIMIT"
        if code in (InferenceCode.POLICY_REJECTED, InferenceCode.RATE_LIMITED):
            return "POLICY_USAGE_LIMIT"
        if code in (RuntimeErrorCode.STATE_UNCERTAIN, TransferCode.STATE_UNCERTAIN,
                    InferenceCode.STATE_UNCERTAIN, InferenceCode.EXECUTION_TIMEOUT):
            return "REMOTE_STATE_UNCERTAIN"
        if code in (InferenceCode.CUDA_FAILED, InferenceCode.GPU_UNAVAILABLE):
            return "GPU_CPU_PATH"
        if code in (RuntimeErrorCode.NETWORK_TIMEOUT, RuntimeErrorCode.NETWORK_ERROR,
                    TransferCode.NETWORK_TIMEOUT, TransferCode.CONNECTION_REJECTED,
                    InferenceCode.CONNECTION_FAILED):
            return "NETWORK_ERROR"
        return "COLAB_UNAVAILABLE"

    def transcribe(self, source_path, cancellation_token: CancellationToken,
                   event_callback, progress_callback, *, offline_account=None) -> TranscriptionResult:
        """offline_account: the preflight-verified account binding of a launch
        that created no Runtime; then only the cache and raw responses are used."""
        if not self._lock.acquire(blocking=False):
            raise PipelineError("FILE_EXECUTION_BUSY")
        token = cancellation_token
        requested = lambda: token.is_stop_requested or token.is_cancel_requested
        transfer = inference = lease = source = None
        lease_held = False
        checkpoint = None
        checkpoint_started = False
        execution_id = uuid.uuid4().hex
        completed, signals, result, error = {}, set(), None, None
        diagnostic = None
        chunk_index = None
        stage = "preparation"
        state, used_cache, clear_cache, cache_failed = "FAILED", False, False, False
        try:
            token.raise_if_requested()
            source = Path(source_path).resolve(strict=True)
            if not source.is_file() or source.suffix.lower() != ".mp3" or source.stat().st_size <= 0:
                raise PipelineError("SOURCE_INVALID", "INPUT_INVALID")
            lock_dir, checkpoint_path = self._lock_paths(source)
            lease = OwnershipStore(lock_dir).transaction()
            try:
                lease.__enter__()
                lease_held = True
            except RuntimeClientError:
                raise PipelineError("FILE_EXECUTION_BUSY", "FILE_EXECUTION_BUSY") from None
            checkpoint = checkpoint_path
            self._check_prior(checkpoint)
            self._checkpoint(checkpoint, execution_id, "ACTIVE")
            checkpoint_started = True
            fingerprint = (_sha256(source), source.stat().st_size, source.stat().st_mtime_ns)
            if offline_account is None:
                set_retry_abort = getattr(self.ownership.client, "set_retry_abort", None)
                if callable(set_retry_abort):
                    set_retry_abort(requested)  # a stop ends bounded read re-checks (#303)
                bound = _BoundRuntime(self.ownership)
                runtime = bound.get_owned_runtime()
                self.ownership.client.get_subscription()  # FREE is not proof of zero paid-CU usage
                account = bound.identity[2]
            else:
                bound = runtime = None
                account = offline_account
            token.raise_if_requested()
            chunks = self.splitter.split(source, CHUNK_SECONDS, token)
            token.raise_if_requested()
            proof = self._plan(chunks, source)
            signature = self._signature(fingerprint[0], proof, account)
            if (_sha256(source), source.stat().st_size, source.stat().st_mtime_ns) != fingerprint:
                clear_cache = True
                raise PipelineError("SOURCE_CHANGED", "INPUT_INVALID")
            stage = "cache_load"
            completed = self._load_cache(source, signature, chunks, proof)
            stage = "raw_recovery"
            for chunk in chunks:
                if chunk.index in completed:
                    continue
                raw = self._load_raw(source, signature, chunk, proof[chunk.index])
                if raw is not None:
                    # A stored GPU result: normalized locally, no Runtime work.
                    chunk_index = chunk.index
                    completed[chunk.index] = self._accept_raw(raw, chunk, proof[chunk.index], event_callback)
                    self.cache.save(source, signature, completed)
            chunk_index = None
            used_cache = bool(completed)
            progress_callback(len(completed) / len(chunks) if len(completed) < len(chunks) else 0.0)
            if len(completed) != len(chunks) and offline_account is not None:
                raise PipelineError("RUNTIME_REQUIRED", "RUNTIME_REQUIRED")
            if len(completed) != len(chunks):
                stage = "preparation"
                transfer = self._transfer_factory(
                    runtime.connection_info, http_request=self._http, cancel_requested=requested)
                inference = self._inference_factory(
                    bound, transfer, http_request=self._http, ws_connect=self._ws,
                    reuse_kernel=True, cancel_requested=requested)
                bound.listeners += [transfer.install_connection, inference.install_connection]
                if self._provisioning_authorizer is not None:
                    from src.services.colab_model_provisioner import ColabModelProvisioner
                    def provision_event(event):
                        self._provisioning_event(event)
                        event_callback("info", "ColabProvisioning:" + event["state"], event["message"])
                    provisioner = ColabModelProvisioner(
                        inference, authorizer=self._provisioning_authorizer, emit=provision_event)
                    try:
                        self.provisioning_report = provisioner.run()
                    finally:
                        if inference.provisioning_uncertain:
                            signals.add("REMOTE_STATE_UNCERTAIN")
                readiness = inference.prepare()
                signals.add("GPU_CPU_PATH" if readiness["device"] == "cpu" else "COLAB_AVAILABLE")
                token.raise_if_requested()
                transfer.prepare()
            for chunk in chunks:
                token.raise_if_requested()
                if chunk.index in completed:
                    continue
                chunk_index = chunk.index
                stage = "upload"
                bound.get_owned_runtime()  # recheck exact account/Runtime before each upload
                token.raise_if_requested()
                for attempt in range(2):
                    token.raise_if_requested()
                    # Uncertainty from any other source (provisioning, an earlier
                    # attempt) must survive a recovery of this upload.
                    uncertain_before = "REMOTE_STATE_UNCERTAIN" in signals
                    upload = transfer.upload(chunk.index, chunk.path)
                    if upload.status is TransferStatus.STATE_UNCERTAIN:
                        signals.add("REMOTE_STATE_UNCERTAIN")
                    token.raise_if_requested()
                    if (upload.retryable and upload.error_code in (
                            TransferCode.NETWORK_TIMEOUT, TransferCode.CONNECTION_REJECTED)
                            and not upload.remote_may_exist and attempt == 0):
                        event_callback("warning", "Colab", "전송 전 연결을 한 번 다시 확인합니다.")
                        continue
                    break
                if (upload.status is TransferStatus.STATE_UNCERTAIN and upload.all_chunks_sent
                        and upload.ownership is RemoteOwnership.OWNED):
                    # Every request was sent and the first 201 proved we created
                    # the file; only a reply was lost. One read-only GET decides:
                    # a matching remote SHA256 promotes it, anything else (size
                    # only, mismatch, no hash, failed GET) keeps the stop (#296).
                    failed = upload
                    upload = transfer.reconcile(chunk.index)
                    if upload.status is TransferStatus.VERIFIED:
                        if not uncertain_before:
                            signals.discard("REMOTE_STATE_UNCERTAIN")  # only this upload's doubt
                        event_callback("warning", "ColabUploadRecovered", json.dumps(
                            {"chunk": chunk.index, **self._upload_facts(failed)}, sort_keys=True))
                if (upload.ownership is not RemoteOwnership.OWNED or not upload.completed
                        or not upload.all_chunks_sent or upload.chunks_acknowledged != upload.chunks_total):
                    if upload.status is TransferStatus.STATE_UNCERTAIN:
                        signals.add("REMOTE_STATE_UNCERTAIN")
                    diagnostic = self._upload_diagnostic(upload)
                    raise PipelineError((upload.error_code or TransferCode.NOT_OWNED).value,
                                        self._signal(TransferError(upload.error_code or TransferCode.NOT_OWNED)))
                if upload.sha256 != proof[chunk.index][3]:
                    raise PipelineError("CHUNK_CHANGED", "INPUT_INVALID")
                stage = "inference"
                report = inference.run(chunk.index)
                if report.execution_started and not (report.execute_reply_received and report.iopub_idle_received):
                    signals.add("REMOTE_STATE_UNCERTAIN")
                token.raise_if_requested()
                if report.status != "OK":
                    diagnostic = report.diagnostic
                    if report.status == "STATE_UNCERTAIN":
                        signals.add("REMOTE_STATE_UNCERTAIN")
                    raise InferenceError(report.error_code or InferenceCode.STATE_UNCERTAIN)
                if report.gpu_error:
                    signals.add("GPU_CPU_PATH")
                # Persist the verified (hash-bound) chunk before judging any remote
                # cleanup: a slow or failed remote DELETE never costs a validated
                # transcript (live run 9: dir/kernel DELETEs timed out, then had
                # in fact completed).
                stage = "raw_save"
                self._save_raw(source, signature, chunk, proof[chunk.index], report.raw)
                stage = "normalization"
                completed[chunk.index] = self._accept_raw(report.raw, chunk, proof[chunk.index], event_callback)
                stage = "cache_save"
                self.cache.save(source, signature, completed)
                unclean = not report.cleanup.files_deleted or not report.cleanup.kernel_retained
                if unclean and len(completed) < len(chunks):
                    # The next chunk needs this kernel and output dir.
                    raise PipelineError("INFERENCE_CLEANUP_REQUIRED", "CLEANUP_REQUIRED")
                # Last chunk: the final inference.cleanup() below re-checks kernel
                # and files; only its verdict decides completion.
                if len(completed) < len(chunks):
                    progress_callback(len(completed) / len(chunks))
            token.raise_if_requested()
            if (set(completed) != set(range(len(chunks)))
                    or (_sha256(source), source.stat().st_size, source.stat().st_mtime_ns) != fingerprint):
                clear_cache = True
                raise PipelineError("SOURCE_OR_CHUNKS_CHANGED", "INPUT_INVALID")
            chunk_index = None
            stage = "merge"
            for finding in boundary_findings(chunks, completed):
                event_callback("warning", "ColabBoundaryCheck", json.dumps(finding, sort_keys=True))
            result = DirectColabEngine._merge(chunks, completed)
            result.metadata["colab_recovery_cache_used"] = used_cache
            # The cache and raw responses stay until the caller has committed the
            # output bundle (release_cache); a failed write never costs the decode.
            state = "COMPLETED"
            signals.add("COLAB_AVAILABLE")
        except (StopRequested, CancelRequested) as exc:
            error, clear_cache = exc, True
            state = "CANCELLED" if isinstance(exc, CancelRequested) else "STOPPED"
        except Exception as exc:
            error = exc if isinstance(exc, (PipelineError, RuntimeClientError, TransferError, InferenceError, EngineError)) else PipelineError("PIPELINE_FAILED")
            if isinstance(exc, ResultViolation):
                error = PipelineError("CHUNK_RESULT_INVALID", "RESULT_INVALID")
                diagnostic = {**exc.facts, "condition": str(exc)}
            signals.add(self._signal(error))
            if diagnostic is None and getattr(exc, "facts", None):
                diagnostic = dict(exc.facts)  # e.g. account_check / runtime_get (#303)
            if diagnostic is None and inference is not None:
                diagnostic = getattr(inference, "last_diagnostic", None)
            frame = exc.__traceback__
            while frame.tb_next:
                frame = frame.tb_next
            diagnostic = dict(diagnostic or {})
            if diagnostic.get("condition") == "download_transport":
                signals.add("NETWORK_ERROR")
            diagnostic.setdefault("stage", stage)
            diagnostic["chunk"] = chunk_index
            diagnostic["location"] = f"{Path(frame.tb_frame.f_code.co_filename).name}:{frame.tb_lineno}"
        finally:
            inference_cleanup = uploads_cleanup = None
            inference_failed = uploads_failed = False
            try:
                if inference is not None:
                    inference_cleanup = inference.cleanup()
            except Exception:
                inference_failed = True
            try:
                if transfer is not None:
                    uploads_cleanup = transfer.cleanup()
            except Exception:
                uploads_failed = True
            splitter_failed = False
            try:
                self.splitter.cleanup()
            except Exception:
                splitter_failed = True
            if requested() and getattr(error, "code", None) != "FFMPEG_PROCESS_CLEANUP_FAILED":
                error = CancelRequested() if token.is_cancel_requested else StopRequested()
                state = "CANCELLED" if token.is_cancel_requested else "STOPPED"
            preliminary = PipelineCleanup(inference_cleanup, uploads_cleanup, splitter_failed,
                                          False, inference_failed, uploads_failed)
            # A COMPLETED run whose only residue is temp files on the owned Runtime
            # is delivered; close_session deletes that Runtime and the ownership
            # store blocks every launch until it is CLEANED.
            deferred = (state == "COMPLETED" and preliminary.runtime_files_only
                        and "REMOTE_STATE_UNCERTAIN" not in signals)
            if state == "COMPLETED" and preliminary.cleanup_required and not deferred:
                clear_cache = False  # preserve verified results for an explicit FAILED retry
            if source is not None and checkpoint_started and (clear_cache or requested()):
                try:
                    self.cache.clear(source)
                    cache_failed = self.cache._file_dir(source).exists()
                except Exception:
                    cache_failed = True
            cleanup = PipelineCleanup(inference_cleanup, uploads_cleanup, splitter_failed, cache_failed,
                                      inference_failed, uploads_failed)
            deferred = deferred and cleanup.runtime_files_only
            if checkpoint_started:
                checkpoint_status = ("COMPLETED" if deferred else
                                     "CLEANUP_REQUIRED" if cleanup.cleanup_required else
                                     "STATE_UNCERTAIN" if "REMOTE_STATE_UNCERTAIN" in signals else state)
                try:
                    self._checkpoint(checkpoint, execution_id, checkpoint_status)
                except Exception:
                    cleanup = replace(cleanup, checkpoint_failed=True)
                    deferred = False
            if deferred:
                signals.add("REMOTE_FILES_PENDING_RUNTIME_DELETE")
            elif cleanup.cleanup_required:
                signals.add("CLEANUP_REQUIRED")
                if state == "COMPLETED":
                    state = "FAILED"
            code = getattr(error, "code", None) or (
                "CLEANUP_REQUIRED" if cleanup.cleanup_required and not deferred else None)
            self.last_report = PipelineReport(state, code.value if hasattr(code, "value") else code,
                                              tuple(sorted(signals)), tuple(sorted(completed)), used_cache, cleanup,
                                              diagnostic)
            try:
                if lease_held:
                    lease.__exit__(None, None, None)
            except Exception:
                self.last_report = replace(self.last_report, status="FAILED", error_code="CLEANUP_REQUIRED",
                    cleanup=replace(cleanup, lease_failed=True),
                    signals=tuple(sorted(signals | {"CLEANUP_REQUIRED"})))
            finally:
                self._lock.release()
        if self.last_report.cleanup.cleanup_required and not (
                deferred and self.last_report.status == "COMPLETED" and self.last_report.cleanup.runtime_files_only):
            raise PipelineError("CLEANUP_REQUIRED", "CLEANUP_REQUIRED", report=self.last_report) from None
        if error is not None:
            if isinstance(error, (StopRequested, CancelRequested)):
                raise error from None
            code = error.code.value if hasattr(error.code, "value") else error.code
            raise PipelineError(code, self._signal(error), report=self.last_report) from None
        if result.text == "" and result.segments == []:
            # All entries already carry validated live/cached chunk evidence.
            # This file-level capability is issued only AFTER every cleanup and
            # terminal checkpoint/lease operation succeeded, never on failure.
            if any(completed[i].silence_proof is None for i in range(len(chunks))):
                raise PipelineError("SILENCE_NOT_VERIFIED", "RESULT_INVALID")
            result._set_verified_silence(dict(
                version=1, scope="file", engine="official_colab", model_revision=MODEL_REVISION,
                status="complete", duration_seconds=sum(completed[i].silence_proof["duration_seconds"]
                                                       for i in range(len(chunks))),
                chunks_verified=len(chunks), source_sha256=fingerprint[0], source_size=fingerprint[1],
                cleanup_complete=True))
        progress_callback(1.0)  # only after merge and all owned cleanup succeeded
        return result
