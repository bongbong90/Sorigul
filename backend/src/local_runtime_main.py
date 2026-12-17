"""Versioned Local Whisper worker. Stdout is reserved for one JSON response."""

import argparse
import contextlib
import json
import math
import os
import time
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from src.domain.transcription import TranscriptionResult
from src.engines.local_input import access_facts, is_staged_input, os_cause
from src.engines.local_whisper import (
    AUDIO_DECODE_INCOMPLETE,
    EXPECTED_CUDA,
    FFMPEG_DECODE_FAILED,
    PROTOCOL_VERSION,
    TORCH_REQUIREMENT,
    safe_ffmpeg_tail,
)
from src.services.output_bundle import OutputBundleWriter


AUDIO_SAMPLE_RATE = 16000  # whisper.audio.SAMPLE_RATE
DECODE_STDERR_TAIL_BYTES = 2000
_DURATION_PATTERN = re.compile(rb"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
FP16_MIN_VRAM_BYTES = 6 * 1024**3
FP16_RETRYABLE_MARKERS = (
    "cuda",
    "out of memory",
    "oom",
    "half",
    "fp16",
    "float16",
    "cublas",
    "cudnn",
    "not implemented for 'half'",
)


def _cuda_build_detail(torch_module) -> str:
    cuda_version = torch_module.version.cuda
    if cuda_version is None:
        raise RuntimeError(f"CPU-only torch build: {torch_module.__version__}")
    return f"torch={torch_module.__version__}, cuda={cuda_version}"


def _cuda_available_detail(torch_module) -> str:
    device_count = torch_module.cuda.device_count()
    if not torch_module.cuda.is_available() or device_count < 1:
        raise RuntimeError(
            "CUDA runtime unavailable"
            f" (torch={torch_module.__version__}, cuda={torch_module.version.cuda},"
            f" devices={device_count})"
        )
    device_name = torch_module.cuda.get_device_name(0)
    if not device_name:
        raise RuntimeError("CUDA device name unavailable")
    return f"torch={torch_module.__version__}, cuda={torch_module.version.cuda}, device={device_name}"


def _cuda_compute_detail(torch_module) -> str:
    left = torch_module.tensor(
        [[1.0, 2.0], [3.0, 4.0]], device="cuda", dtype=torch_module.float32
    )
    right = torch_module.tensor(
        [[5.0, 6.0], [7.0, 8.0]], device="cuda", dtype=torch_module.float32
    )
    result = torch_module.matmul(left, right)
    torch_module.cuda.synchronize()
    actual = result.cpu().tolist()
    if actual != [[19.0, 22.0], [43.0, 50.0]]:
        raise RuntimeError(f"unexpected CUDA matrix product: {actual!r}")
    return "2x2 CUDA matrix multiply verified"


def _validate_request(request: Any) -> dict:
    if not isinstance(request, dict):
        raise ValueError("request must be a JSON object")
    if type(request.get("protocol_version")) is not int or request["protocol_version"] != PROTOCOL_VERSION:
        raise ValueError("protocol version mismatch")
    if request.get("action") != "transcribe":
        raise ValueError("unsupported action")
    if request.get("model") != "medium":
        raise ValueError("unsupported model")
    expected_options = {
        "language": "ko",
        "task": "transcribe",
        "temperature": 0,
        "beam_size": 5,
        "best_of": 5,
        "patience": 1.0,
        "condition_on_previous_text": False,
    }
    if request.get("options") != expected_options:
        raise ValueError("unsupported transcription options")
    if type(request.get("input_path")) is not str or type(request.get("output_dir")) is not str:
        raise ValueError("input_path/output_dir must be strings")
    source = Path(request["input_path"])
    output = Path(request["output_dir"])
    exe = Path(request.get("ffmpeg_path") or "")
    if (not is_staged_input(source) or not output.is_absolute() or not output.is_dir()
            or exe.name.lower() not in {"ffmpeg", "ffmpeg.exe"}
            or not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK)):
        raise ValueError("invalid staging, output or ffmpeg path")
    return request


def _detect_fp16(torch_module, device: str) -> bool:
    """Use fp16 only for the selected CUDA model on a GPU with at least 6 GiB."""
    if device != "cuda":
        return False
    try:
        if not torch_module.cuda.is_available():
            return False
        torch_module.cuda.get_device_name(0)
        total_memory = torch_module.cuda.get_device_properties(0).total_memory
        return total_memory >= FP16_MIN_VRAM_BYTES
    except Exception:  # noqa: BLE001 - hardware introspection must fail closed
        return False


def _is_fp16_retryable_error(exc: Exception) -> bool:
    if isinstance(exc, (FileNotFoundError, PermissionError, IsADirectoryError)):
        return False
    try:
        lowered = str(exc).lower()
    except Exception:  # pragma: no cover - defensive exception boundary
        return False
    return any(marker in lowered for marker in FP16_RETRYABLE_MARKERS)


class AudioDecodeIncomplete(RuntimeError):
    """ffmpeg exited 0 but delivered less audio than the file declares."""

    def __init__(self, decoded_seconds: float, header_seconds: float, stderr_tail: str):
        super().__init__(
            f"decoded {decoded_seconds:.3f}s (header={header_seconds});"
            f" ffmpeg stderr tail: {stderr_tail}"
        )
        self.decoded_seconds = decoded_seconds
        self.header_seconds = header_seconds
        self.stderr_tail = stderr_tail


class FFmpegDecodeFailed(RuntimeError):
    def __init__(self, exit_code, stderr_tail, decoded_seconds, header_seconds):
        super().__init__(f"Failed to load audio: {stderr_tail}")
        self.exit_code = exit_code
        self.stderr_tail = stderr_tail
        self.decoded_seconds = decoded_seconds
        self.header_seconds = header_seconds


def _header_duration(stderr: bytes) -> Optional[float]:
    match = _DURATION_PATTERN.search(stderr or b"")
    if match is None:
        return None
    hours, minutes, seconds = match.groups()
    value = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return value if math.isfinite(value) and value > 0 else None


class DecodeTimeout(RuntimeError):
    pass


class DurationUnavailable(RuntimeError):
    """Mutagen gave no usable length. access carries the retry decision."""

    def __init__(self, message, reason, access=None):
        super().__init__(message)
        self.access = dict(access or {}, duration_failure=reason)
        self.transient_read = bool(self.access.pop("retryable", False))


def independent_seconds(source):
    from mutagen import MutagenError
    from mutagen.mp3 import MP3

    try:
        duration = float(MP3(source).info.length)
    except (ValueError, OSError, MutagenError) as exc:
        cause = os_cause(exc)
        if cause is not None:
            # Reading the file failed: classify the OS error (and probe an
            # ambiguous denial) the same way Core classifies its copy.
            raise DurationUnavailable("independent duration unavailable", "READ_ERROR",
                                      access_facts(cause, source)) from exc
        # Mutagen parsed the bytes and rejected them: not a read failure.
        reason = "FORMAT_INVALID" if isinstance(exc, MutagenError) else "UNCLASSIFIED"
        raise DurationUnavailable("independent duration unavailable", reason) from exc
    if not math.isfinite(duration) or duration <= 0:
        raise DurationUnavailable("invalid independent duration", "INVALID_DURATION")
    return duration


def _load_verified_audio(source_path, ffmpeg, run=subprocess.run):
    import numpy as np

    expected = independent_seconds(source_path)
    command = [
        str(ffmpeg), "-nostdin", "-threads", "0", "-i", str(source_path),
        "-f", "s16le", "-ac", "1", "-acodec", "pcm_s16le", "-ar", str(AUDIO_SAMPLE_RATE), "-",
    ]
    started = time.monotonic()
    try:
        completed = run(command, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise DecodeTimeout("FFmpeg input decode timed out") from exc
    stderr = completed.stderr or b""
    tail = safe_ffmpeg_tail(stderr[-DECODE_STDERR_TAIL_BYTES:].decode("utf-8", errors="replace"))
    pcm = completed.stdout or b""
    samples = len(pcm) // 2
    decoded = samples / AUDIO_SAMPLE_RATE
    header = _header_duration(stderr)
    facts = {
        "expected_seconds": expected, "header_seconds": header, "sample_count": samples,
        "decoded_seconds": round(decoded, 3), "duration_delta": round(decoded - expected, 3),
        "decode_elapsed": round(time.monotonic() - started, 3), "ffmpeg_exit_code": completed.returncode,
    }
    version = re.match(rb"ffmpeg version ([A-Za-z0-9._+-]{1,100})(?:\s|$)", stderr)
    if version:
        facts["ffmpeg_version"] = version[1].decode("ascii")
    tolerance = max(1.0, expected * 0.005)
    facts.update(pcm_bytes=len(pcm), tolerance=tolerance)
    # FFmpeg can report the demuxing error long before its final progress line.
    read_error = re.search(
        rb"(?im)^(?:\[[^\r\n]+?\]\s*)*(?:error during demuxing: |error reading input|"
        rb"error opening input|read error|input/output error|permission denied\s*$|"
        rb"no such file or directory\s*$|invalid data found when processing input\s*$)",
        stderr,
    )
    line = ""
    if read_error:
        line = stderr[read_error.start():].split(b"\n", 1)[0][:512].decode(errors="replace")
        reason = safe_ffmpeg_tail(line)
        if reason != "[redacted]" and reason not in tail.splitlines():
            tail = safe_ffmpeg_tail(tail + "\n" + reason)
    broken_pcm = not samples or len(pcm) % 2 != 0 or abs(decoded - expected) > tolerance
    if completed.returncode or read_error or broken_pcm:
        open_failure = "no such file or directory" in line.lower() or "error opening input" in line.lower()
        if not completed.returncode and broken_pcm and not open_failure:
            error = AudioDecodeIncomplete(decoded, header, tail)
        else:
            error = FFmpegDecodeFailed(completed.returncode, tail, decoded, header)
        error.facts = facts
        lowered = line.lower()
        stage = ("FFMPEG_OPEN" if "error opening input" in lowered else "FFMPEG_READ") if read_error else "FFMPEG_DECODE"
        if "permission denied" in lowered:
            # FFmpeg 7.1 prints strerror(EACCES) for a sharing violation, a
            # byte-range lock and an ACL denial alike (observed on Windows), at
            # open or while demuxing. Only a read-only probe can separate them.
            access = access_facts(None, source_path)
        elif "no such file or directory" in lowered:
            access = {"access_class": "NOT_FOUND", "retryable": False}
        elif read_error and any(marker in lowered for marker in ("input/output error", "read error",
                                                                 "error reading input")):
            access = {"access_class": "TRANSIENT", "retryable": True}
        else:
            access = {"retryable": False}
        error.transient_read = bool(access.pop("retryable"))
        error.access = dict(access, stage=stage)
        raise error
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    return audio, facts


def _transcribe(request: dict) -> dict:
    source_path = Path(request["input_path"])
    output_dir = Path(request["output_dir"])
    if not source_path.is_file():
        raise ValueError("input file does not exist")
    if not output_dir.is_dir():
        raise ValueError("output directory does not exist")

    # Decode and verify before any model is loaded: a short decode fails
    # fast and is never transcribed as a whole recording.
    audio, audio_facts = _load_verified_audio(source_path, request["ffmpeg_path"])
    phase = output_dir / "pcm.pending"
    phase.write_text(json.dumps(audio_facts), encoding="utf-8")
    phase.replace(output_dir / "pcm.ready")
    import torch
    import whisper

    device = "cpu"
    model = None
    if torch.cuda.is_available():
        try:
            model = whisper.load_model("medium", device="cuda")
            device = "cuda"
        except Exception as exc:  # noqa: BLE001 - prescribed CPU fallback
            print(f"CUDA model load failed; using CPU: {exc}", file=sys.stderr, flush=True)
    if model is None:
        model = whisper.load_model("medium", device="cpu")

    options = dict(request["options"])
    options["fp16"] = _detect_fp16(torch, device)
    # Same inference options as before; only the already verified waveform
    # is passed instead of the path (Whisper would decode the path itself).
    try:
        payload = model.transcribe(audio, **options)
    except Exception as exc:  # noqa: BLE001 - prescribed fp16 fallback
        if options["fp16"] and _is_fp16_retryable_error(exc):
            print("fp16 fallback", file=sys.stderr, flush=True)
            options["fp16"] = False
            payload = model.transcribe(audio, **options)
        else:
            raise

    result = TranscriptionResult.from_engine_payload(payload)
    paths = OutputBundleWriter().commit(output_dir / source_path.name, result)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "ok": True,
        "status": "DONE",
        "device": device,
        "outputs": {key: str(value) for key, value in paths.as_dict().items()},
        "audio": audio_facts,
        "error": None,
    }


def _self_test() -> dict:
    import torch
    import whisper  # noqa: F401

    if torch.__version__ != TORCH_REQUIREMENT.removeprefix("torch=="):
        raise RuntimeError("torch requirement mismatch")
    if torch.version.cuda != EXPECTED_CUDA:
        raise RuntimeError("CUDA version mismatch")
    _cuda_build_detail(torch)
    _cuda_available_detail(torch)
    _cuda_compute_detail(torch)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "ok": True,
        "status": "DONE",
        "device": "cuda",
        "outputs": {},
        "error": None,
    }


def _failure(exc: Exception) -> dict:
    error = {"code": "LOCAL_RUNTIME_ERROR", "message": str(exc)}
    if isinstance(exc, DurationUnavailable):
        error = {"code": "INPUT_DURATION_UNKNOWN", "message": "independent duration unavailable",
                 **exc.access, "stage": "DURATION_PROBE", "transient_read": exc.transient_read}
    elif isinstance(exc, DecodeTimeout):
        error = {"code": "FFMPEG_TIMEOUT", "message": "input decode timed out"}
    elif isinstance(exc, (AudioDecodeIncomplete, FFmpegDecodeFailed)):
        error = {
            "code": AUDIO_DECODE_INCOMPLETE if isinstance(exc, AudioDecodeIncomplete) else FFMPEG_DECODE_FAILED,
            "message": str(exc),
            "ffmpeg_exit_code": 0 if isinstance(exc, AudioDecodeIncomplete) else exc.exit_code,
            "ffmpeg_stderr_tail": exc.stderr_tail,
            "decoded_seconds": round(exc.decoded_seconds, 3),
        }
        error.update(getattr(exc, "facts", {}))
        error.update(getattr(exc, "access", {}))
        error["transient_read"] = getattr(exc, "transient_read", False)
        if exc.header_seconds is not None:
            error["header_seconds"] = round(exc.header_seconds, 3)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "ok": False,
        "status": "FAILED",
        "error": error,
    }


def _write_response(response: dict) -> None:
    # This is a byte protocol, not console text. Bypass the locale-dependent
    # TextIOWrapper even for frozen Windows workers and inherited code pages.
    payload = (json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sorigul-local-whisper")
    parser.add_argument("--request", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if args.self_test:
                response = _self_test()
            else:
                if args.request is not None:
                    request = json.loads(args.request.read_text(encoding="utf-8"))
                else:
                    request = json.load(sys.stdin)
                response = _transcribe(_validate_request(request))
        _write_response(response)
        return 0 if response["ok"] else 1
    except Exception as exc:  # noqa: BLE001 - stable protocol boundary, no traceback
        _write_response(_failure(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
