"""P0-C final: transient vs. permanent input access failures (Mutagen, FFmpeg, Core copy).

Two kinds of test, reported separately:
- REAL: an actual Windows sharing violation, byte-range lock or ACL denial is held
  on the file while the real Mutagen / FFmpeg / Core copy runs.
- INJECTED: exceptions, FFmpeg stderr and probe results are scripted.
"""
import errno
import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import local_runtime_main as worker
from src.domain.transcription import CancellationToken, EngineError
from src.engines import local_input, local_whisper
from test_local_and_output import FakeCuda, FakeModel, FakeWhisper, runtime_dir, success_popen  # noqa: F401
from test_local_input_recovery import audio_file, executable, fast  # noqa: F401

windows_only = pytest.mark.skipif(os.name != "nt", reason="real Windows file sharing and locking")


@contextmanager
def hold(path, mode):
    """A real OS condition on path for as long as the context is open."""
    if mode == "share":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)  # share mode 0
        assert handle != wintypes.HANDLE(-1).value
        try:
            yield
        finally:
            kernel.CloseHandle(handle)
    elif mode == "lock":
        import msvcrt
        size = path.stat().st_size
        with open(path, "rb") as stream:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, size)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, size)
    else:
        user = os.environ.get("USERNAME", "")
        denied = subprocess.run(["icacls", str(path), "/deny", f"{user}:(RD)"], capture_output=True)
        if denied.returncode:
            pytest.skip("icacls deny unavailable")
        try:
            yield
        finally:
            subprocess.run(["icacls", str(path), "/remove:d", user], capture_output=True, check=True)


def local_events(events, level=None):
    return [json.loads(e[2]) for e in events if e[1] == "LocalInput" and (level is None or e[0] == level)]


# CF-01, CF-02, CF-04, CF-06, CF-07, CF-09, CF-11, CF-13 with real OS conditions.
@windows_only
@pytest.mark.parametrize("mode,stage,recovers,probe,code", [
    ("share", "duration", True, "SHARING_VIOLATION", "INPUT_DURATION_UNKNOWN"),
    ("lock", "duration", True, "LOCK_VIOLATION", "INPUT_DURATION_UNKNOWN"),
    ("deny", "duration", False, "ACCESS_DENIED", "INPUT_DURATION_UNKNOWN"),
    ("share", "ffmpeg", True, "SHARING_VIOLATION", "FFMPEG_DECODE_FAILED"),
    ("lock", "ffmpeg", True, "LOCK_VIOLATION", "FFMPEG_DECODE_FAILED"),
    ("deny", "ffmpeg", False, "ACCESS_DENIED", "FFMPEG_DECODE_FAILED"),
    ("share", "core", True, "SHARING_VIOLATION", "INPUT_ACCESS_ERROR"),
])
def test_real_os_condition_recovers_only_when_transient(
    mode, stage, recovers, probe, code, executable, runtime_dir, tmp_path, monkeypatch, fast
):
    source = audio_file(tmp_path, executable)
    original = source.read_bytes()
    model = FakeModel()
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=FakeCuda(False)))
    monkeypatch.setitem(sys.modules, "whisper", FakeWhisper(model))
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg_path", lambda: str(executable))
    requests, events, held = [], [], ExitStack()
    real_seconds, real_decode, real_prepare = worker.independent_seconds, worker._load_verified_audio, local_input.prepare

    def seconds(path):
        if stage == "duration" and len(requests) == 1:
            held.enter_context(hold(path, mode))
        return real_seconds(path)

    def decode(path, ffmpeg):
        def run(cmd, **kwargs):
            if stage == "ffmpeg" and len(requests) == 1:
                held.enter_context(hold(path, mode))
            return subprocess.run(cmd, **kwargs)
        return real_decode(path, ffmpeg, run=run)

    def prepare(src, dest, known, token, deadline):
        if stage == "core" and not events_seen_warning():
            held.enter_context(hold(src, mode))
        return real_prepare(src, dest, known, token, deadline)

    def events_seen_warning():
        return any(e[0] == "warning" for e in events)

    monkeypatch.setattr(worker, "independent_seconds", seconds)
    monkeypatch.setattr(worker, "_load_verified_audio", decode)
    monkeypatch.setattr(local_input, "prepare", prepare)

    def spawn(command, stdout, **kwargs):
        request = worker._validate_request(json.loads(Path(command[2]).read_text("utf-8")))
        requests.append(Path(request["input_path"]))
        try:
            response = worker._transcribe(request)
        except Exception as exc:  # the worker's protocol boundary (main)
            response = worker._failure(exc)
        finally:
            held.close()  # the condition is gone before the next attempt
        stdout.write(json.dumps(response).encode())
        return SimpleNamespace(wait=lambda timeout: 0 if response["ok"] else 1)

    def event(*args):
        events.append(args)
        if args[0] == "warning":
            held.close()

    engine = local_whisper.LocalWhisperEngine(runtime_dir, popen=spawn)
    try:
        if recovers:
            engine.transcribe(source, CancellationToken(), event, lambda v: None)
            assert len(model.calls) == 1
            assert local_events(events)[-1]["input_status"] == "RECOVERED"
        else:
            with pytest.raises(EngineError) as caught:
                engine.transcribe(source, CancellationToken(), event, lambda v: None)
            assert caught.value.code == code and not caught.value.retryable
            assert not model.calls
    finally:
        held.close()

    first = local_events(events, "warning")[0]
    assert first["attempt"] == 1 and first["code"] == code
    assert first["access_class"] == "ACCESS_AMBIGUOUS" and first["probe_result"] == probe
    assert first["retryable"] is recovers and first["next_attempt"] == (2 if recovers else None)
    assert first["input_status"] == ("RETRYING" if recovers else "NOT_RETRYABLE")
    assert first["stage"] == {"duration": "DURATION_PROBE", "ffmpeg": "FFMPEG_OPEN", "core": "CORE_PREPARE"}[stage]
    if stage != "ffmpeg":
        assert first["os_errno"] == errno.EACCES  # the C runtime hides the winerror
    expected_requests = (2 if recovers else 1) if stage != "core" else 1
    assert len(requests) == len(set(requests)) == expected_requests
    assert all(not p.exists() for p in requests)
    text = "\n".join(e[2] for e in events)
    assert str(tmp_path) not in text and source.name not in text
    assert source.read_bytes() == original


# CF-03, CF-04, CF-05 (injected Mutagen exceptions).
class Sharing(PermissionError):
    winerror = property(lambda self: 32)


def wrapped(inner):
    from mutagen import MutagenError
    try:
        raise MutagenError(inner) from inner
    except MutagenError as exc:
        return exc


def implicit_context():
    from mutagen import MutagenError
    try:
        try:
            raise OSError(errno.EIO, "io")
        except OSError:
            raise MutagenError("parse")
    except MutagenError as exc:
        return exc


@pytest.mark.parametrize("make,probe,reason,access,transient", [
    (lambda: wrapped(OSError(errno.EIO, "io")), None, "READ_ERROR", "TRANSIENT", True),
    (lambda: __import__("mutagen.mp3").mp3.error(OSError(errno.EBUSY, "busy")), None, "READ_ERROR", "TRANSIENT", True),
    (lambda: wrapped(Sharing(errno.EACCES, "x")), None, "READ_ERROR", "TRANSIENT", True),
    (lambda: wrapped(PermissionError(errno.EACCES, "x")), ("SHARING_VIOLATION", 32), "READ_ERROR", "ACCESS_AMBIGUOUS", True),
    (lambda: wrapped(PermissionError(errno.EACCES, "x")), ("ACCESSIBLE", 0), "READ_ERROR", "ACCESS_AMBIGUOUS", True),
    (lambda: wrapped(PermissionError(errno.EACCES, "x")), ("ACCESS_DENIED", 5), "READ_ERROR", "ACCESS_AMBIGUOUS", False),
    (lambda: wrapped(PermissionError(errno.EACCES, "x")), ("UNCLASSIFIED", 1920), "READ_ERROR", "ACCESS_AMBIGUOUS", False),
    (lambda: wrapped(PermissionError(errno.EACCES, "x")), OSError, "READ_ERROR", "ACCESS_AMBIGUOUS", False),
    (lambda: wrapped(FileNotFoundError(errno.ENOENT, "x")), None, "READ_ERROR", "NOT_FOUND", False),
    (lambda: wrapped(OSError(errno.EINVAL, "x")), None, "READ_ERROR", "UNCLASSIFIED", False),
    (lambda: __import__("mutagen.mp3").mp3.HeaderNotFoundError("no header"), None, "FORMAT_INVALID", None, False),
    (implicit_context, None, "FORMAT_INVALID", None, False),
    (lambda: ValueError("x"), None, "UNCLASSIFIED", None, False),
])
def test_mutagen_failure_classification(make, probe, reason, access, transient, monkeypatch, tmp_path):
    import mutagen.mp3
    probed = []

    def fake_probe(path):
        probed.append(path)
        if probe is OSError:
            raise OSError("probe failed")
        return probe

    monkeypatch.setattr(local_input, "probe_read", fake_probe)
    def fail(path):
        raise make()
    monkeypatch.setattr(mutagen.mp3, "MP3", fail)
    with pytest.raises(worker.DurationUnavailable) as caught:
        worker.independent_seconds(tmp_path / "input.mp3")
    error = worker._failure(caught.value)["error"]
    assert error["code"] == "INPUT_DURATION_UNKNOWN" and error["stage"] == "DURATION_PROBE"
    assert error["duration_failure"] == reason and error.get("access_class") == access
    assert error["transient_read"] is transient
    assert bool(probed) == (access == "ACCESS_AMBIGUOUS")
    assert str(tmp_path) not in json.dumps(error)


def test_real_corrupt_mp3_and_invalid_length_stay_final(tmp_path, monkeypatch):
    bad = tmp_path / "bad.mp3"
    bad.write_bytes(b"\0" * 4096)
    with pytest.raises(worker.DurationUnavailable) as corrupt:
        worker.independent_seconds(bad)
    assert corrupt.value.access["duration_failure"] == "FORMAT_INVALID" and not corrupt.value.transient_read
    import mutagen.mp3
    monkeypatch.setattr(mutagen.mp3, "MP3", lambda p: SimpleNamespace(info=SimpleNamespace(length=float("nan"))))
    with pytest.raises(worker.DurationUnavailable) as invalid:
        worker.independent_seconds(bad)
    assert invalid.value.access == {"duration_failure": "INVALID_DURATION"} and not invalid.value.transient_read


# CF-06, CF-07, CF-08 (injected FFmpeg 7.1 stderr; format observed on Windows).
OPEN_DENIED = (b"[in#0 @ 0000017bf9d44840] Error opening input: Permission denied\n"
               b"Error opening input file C:\\Users\\name\\lecture.mp3.\n"
               b"Error opening input files: Permission denied\n")


@pytest.mark.parametrize("stderr,probe,stage,access,transient", [
    (OPEN_DENIED, ("SHARING_VIOLATION", 32), "FFMPEG_OPEN", "ACCESS_AMBIGUOUS", True),
    (OPEN_DENIED, ("LOCK_VIOLATION", 33), "FFMPEG_OPEN", "ACCESS_AMBIGUOUS", True),
    (OPEN_DENIED, ("ACCESSIBLE", 0), "FFMPEG_OPEN", "ACCESS_AMBIGUOUS", True),
    (OPEN_DENIED, ("ACCESS_DENIED", 5), "FFMPEG_OPEN", "ACCESS_AMBIGUOUS", False),
    (OPEN_DENIED, ("NOT_FOUND", 2), "FFMPEG_OPEN", "ACCESS_AMBIGUOUS", False),
    (OPEN_DENIED, ("UNCLASSIFIED", 1920), "FFMPEG_OPEN", "ACCESS_AMBIGUOUS", False),
    (OPEN_DENIED, OSError, "FFMPEG_OPEN", "ACCESS_AMBIGUOUS", False),
    (b"[in#0 @ 01] Error opening input: No such file or directory\n", None, "FFMPEG_OPEN", "NOT_FOUND", False),
    (b"[in#0 @ 01] Error opening input: Input/output error\n", None, "FFMPEG_OPEN", "TRANSIENT", True),
    (b"[in#0 @ 01] Error opening input: Invalid data found when processing input\n", None, "FFMPEG_OPEN", None, False),
    (b"[in#0/mp3 @ f] Error during demuxing: Permission denied\n", ("ACCESSIBLE", 0), "FFMPEG_READ", "ACCESS_AMBIGUOUS", True),
    (b"[in#0/mp3 @ f] Error during demuxing: Permission denied\n", ("ACCESS_DENIED", 5), "FFMPEG_READ", "ACCESS_AMBIGUOUS", False),
    (b"[in#0/mp3 @ f] Error during demuxing: Input/output error\n", None, "FFMPEG_READ", "TRANSIENT", True),
])
def test_ffmpeg_open_and_read_failure_classification(stderr, probe, stage, access, transient, monkeypatch):
    probed = []

    def fake_probe(path):
        probed.append(path)
        if probe is OSError:
            raise OSError("probe failed")
        return probe

    monkeypatch.setattr(local_input, "probe_read", fake_probe)
    monkeypatch.setattr(worker, "independent_seconds", lambda p: 2.0)
    with pytest.raises(worker.FFmpegDecodeFailed) as caught:
        worker._load_verified_audio(Path("input.mp3"), sys.executable, run=lambda *a, **kw:
                                    SimpleNamespace(returncode=4294967283, stdout=b"", stderr=stderr))
    error = worker._failure(caught.value)["error"]
    assert error["stage"] == stage and error.get("access_class") == access
    assert error["transient_read"] is transient
    assert bool(probed) == (access == "ACCESS_AMBIGUOUS")
    if probe not in (None, OSError):
        assert error["probe_result"] == probe[0] and error["probe_code"] == probe[1]
    assert "Users" not in json.dumps(error)


# CF-09, CF-10, CF-12, CF-13 (scripted worker responses through the Core retry loop).
@pytest.mark.parametrize("code", ["INPUT_DURATION_UNKNOWN", "FFMPEG_DECODE_FAILED"])
@pytest.mark.parametrize("failures,transient,pcm_ready", [
    (1, True, False), (2, True, False), (3, True, False), (1, False, False), (1, True, True),
])
def test_core_retries_worker_classified_failures(code, failures, transient, pcm_ready,
                                                 tmp_path, runtime_dir, fast, monkeypatch):
    src = tmp_path / "lesson.mp3"
    src.write_bytes(b"abc")
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg_path", lambda: sys.executable)
    requests, inferences, events = [], [], []
    error = {"code": code, "message": f"{src} could not be read", "path": str(src),
             "stage": "DURATION_PROBE" if code == "INPUT_DURATION_UNKNOWN" else "FFMPEG_OPEN",
             "access_class": "ACCESS_AMBIGUOUS", "probe_result": "SHARING_VIOLATION", "probe_code": 32,
             "os_errno": 13, "transient_read": transient, "duration_failure": "READ_ERROR"}

    def spawn(command, **kwargs):
        request = json.loads(Path(command[2]).read_text("utf-8"))
        requests.append(request["input_path"])
        if len(requests) <= failures:
            if pcm_ready:
                (Path(request["output_dir"]) / "pcm.ready").write_text("{}")
            kwargs["stdout"].write(json.dumps(dict(protocol_version=local_whisper.PROTOCOL_VERSION, ok=False,
                                                   status="FAILED", error=error)).encode())
            return SimpleNamespace(wait=lambda timeout: 1)
        inferences.append(request)
        return success_popen([])(command, **kwargs)

    engine = local_whisper.LocalWhisperEngine(runtime_dir, popen=spawn)
    recovers = transient and not pcm_ready and failures < 3
    if recovers:
        engine.transcribe(src, CancellationToken(), lambda *e: events.append(e), lambda v: None)
        assert local_events(events)[-1]["input_status"] == "RECOVERED"
    else:
        with pytest.raises(EngineError) as caught:
            engine.transcribe(src, CancellationToken(), lambda *e: events.append(e), lambda v: None)
        assert caught.value.code == code
    assert len(inferences) == (1 if recovers else 0)
    attempts = failures + 1 if recovers else (3 if transient and not pcm_ready else 1)
    assert len(requests) == len(set(requests)) == attempts
    warnings = local_events(events, "warning")
    assert [w["attempt"] for w in warnings] == list(range(1, len(warnings) + 1))
    assert all(w["stage"] == error["stage"] and w["probe_result"] == "SHARING_VIOLATION" and w["os_errno"] == 13
               for w in warnings)
    statuses = [w["input_status"] for w in warnings]
    if recovers:
        assert statuses == ["RETRYING"] * failures
    elif transient and not pcm_ready:
        assert statuses == ["RETRYING", "RETRYING", "EXHAUSTED"]
    else:
        assert statuses == ["NOT_RETRYABLE"] and warnings[0]["next_attempt"] is None
    text = "\n".join(e[2] for e in events)
    assert str(tmp_path) not in text and "lesson" not in text


def test_input_failure_facts_drop_unvalidated_values():
    facts = local_whisper._input_failure_facts({
        "stage": "C:\\Users\\name\\lecture.mp3", "access_class": "TRANSIENT", "probe_result": "maybe",
        "os_errno": -1, "os_winerror": 2**40, "probe_code": "32", "transient_read": "yes",
        "duration_failure": "READ_ERROR",
    })
    assert facts == {"access_class": "TRANSIENT", "duration_failure": "READ_ERROR"}


def test_core_copy_access_error_uses_same_policy(tmp_path, monkeypatch):
    target = tmp_path / "lecture.mp3"
    monkeypatch.setattr(local_input, "probe_read", lambda path: ("SHARING_VIOLATION", 32))
    shared = local_input.access_error(PermissionError(errno.EACCES, "denied", str(target)))
    assert shared.retryable and shared.diagnostic["probe_result"] == "SHARING_VIOLATION"
    monkeypatch.setattr(local_input, "probe_read", lambda path: ("ACCESS_DENIED", 5))
    assert not local_input.access_error(PermissionError(errno.EACCES, "denied", str(target))).retryable
    # Without a path there is nothing to probe: an ambiguous denial stays final.
    assert local_input.access_error(PermissionError(errno.EACCES, "denied")).diagnostic["probe_result"] == "NOT_RUN"
    full = local_input.access_error(OSError(errno.ENOSPC, "full"))
    assert full.code == "INPUT_DISK_FULL" and not full.retryable
    assert str(tmp_path) not in json.dumps(shared.diagnostic)


@windows_only
def test_real_probe_distinguishes_os_states(tmp_path):
    target = tmp_path / "input.mp3"
    target.write_bytes(b"ID3" + b"\0" * 64)
    assert local_input.probe_read(target) == ("ACCESSIBLE", 0)
    with hold(target, "share"):
        assert local_input.probe_read(target) == ("SHARING_VIOLATION", 32)
    with hold(target, "lock"):
        assert local_input.probe_read(target) == ("LOCK_VIOLATION", 33)
    with hold(target, "deny"):
        assert local_input.probe_read(target) == ("ACCESS_DENIED", 5)
    assert local_input.probe_read(tmp_path / "missing.mp3") == ("NOT_FOUND", 2)
    assert target.read_bytes().startswith(b"ID3")


# P0-C final patch: short PCM (AUDIO_DECODE_INCOMPLETE) must honour the
# worker's access classification. Worker error creation, JSON protocol and the
# Core retry decision run together; FFmpeg really exits 0 with short PCM
# (output capped at 0.3 s) and the demux error line is appended to its stderr.
DEMUX_DENIED = b"\n[in#0/mp3 @ 000001fb] Error during demuxing: Permission denied\n"


@pytest.mark.parametrize("scenario,recovers,probe", [
    ("plain", True, None),                       # FP-01: the observed symptom
    pytest.param("share", True, "SHARING_VIOLATION", marks=windows_only),  # FP-02
    pytest.param("lock", True, "LOCK_VIOLATION", marks=windows_only),      # FP-03
    ("accessible", True, "ACCESSIBLE"),          # FP-04
    pytest.param("deny", False, "ACCESS_DENIED", marks=windows_only),      # FP-05, FP-12
    ("unclassified", False, "UNCLASSIFIED"),     # FP-06
])
def test_short_pcm_retry_follows_worker_access_classification(
    scenario, recovers, probe, executable, runtime_dir, tmp_path, monkeypatch, fast
):
    source = audio_file(tmp_path, executable)
    original = source.read_bytes()
    model = FakeModel()
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=FakeCuda(False)))
    monkeypatch.setitem(sys.modules, "whisper", FakeWhisper(model))
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg_path", lambda: str(executable))
    if scenario == "unclassified":
        monkeypatch.setattr(local_input, "probe_read", lambda path: ("UNCLASSIFIED", 1920))
    requests, events, samples, held = [], [], [], ExitStack()
    real_decode = worker._load_verified_audio

    def decode(path, ffmpeg):
        def run(cmd, **kwargs):
            first = len(requests) == 1
            if first:
                cmd = [*cmd[:-1], "-t", "0.3", cmd[-1]]
            proc = subprocess.run(cmd, **kwargs)
            samples.append(len(proc.stdout) // 2)
            if not first or scenario == "plain":
                return proc
            assert proc.returncode == 0
            if scenario in {"share", "lock", "deny"}:
                held.enter_context(hold(path, scenario))  # real state seen by the probe
            return SimpleNamespace(returncode=0, stdout=proc.stdout, stderr=proc.stderr + DEMUX_DENIED)
        return real_decode(path, ffmpeg, run=run)

    monkeypatch.setattr(worker, "_load_verified_audio", decode)

    def spawn(command, stdout, **kwargs):
        request = worker._validate_request(json.loads(Path(command[2]).read_text("utf-8")))
        requests.append(Path(request["input_path"]))
        try:
            response = worker._transcribe(request)
        except Exception as exc:  # the worker's protocol boundary (main)
            response = worker._failure(exc)
        finally:
            held.close()
        stdout.write(json.dumps(response).encode())
        return SimpleNamespace(wait=lambda timeout: 0 if response["ok"] else 1)

    engine = local_whisper.LocalWhisperEngine(runtime_dir, popen=spawn)
    try:
        if recovers:
            result = engine.transcribe(source, CancellationToken(), lambda *e: events.append(e), lambda v: None)
            # Inference only on the complete PCM of the second, new staging.
            assert len(model.calls) == 1 and len(model.calls[0][0]) == samples[-1] > 4800
            assert result.metadata["decoded_duration_seconds"] > 3.9
            assert local_events(events)[-1]["input_status"] == "RECOVERED"
        else:
            with pytest.raises(EngineError) as caught:
                engine.transcribe(source, CancellationToken(), lambda *e: events.append(e), lambda v: None)
            assert caught.value.code == "AUDIO_DECODE_INCOMPLETE" and not caught.value.retryable
            assert not model.calls
    finally:
        held.close()

    assert samples[0] == 4800
    assert len(requests) == len(set(requests)) == (2 if recovers else 1)
    assert all(not p.exists() for p in requests)
    first = local_events(events, "warning")[0]
    assert first["code"] == "AUDIO_DECODE_INCOMPLETE" and first["attempt"] == 1
    assert first["ffmpeg_exit_code"] == 0 and first["sample_count"] == 4800
    assert first["retryable"] is recovers and first["next_attempt"] == (2 if recovers else None)
    assert first["input_status"] == ("RETRYING" if recovers else "NOT_RETRYABLE")
    if scenario == "plain":
        assert first["stage"] == "FFMPEG_DECODE" and "access_class" not in first and "probe_result" not in first
    else:
        assert first["stage"] == "FFMPEG_READ" and first["access_class"] == "ACCESS_AMBIGUOUS"
        assert first["probe_result"] == probe and first["transient_read"] is recovers
    text = "\n".join(e[2] for e in events)
    assert str(tmp_path) not in text and source.name not in text
    assert source.read_bytes() == original


# FP-02..FP-07, FP-11 at the Core boundary, including classes the real worker
# does not produce for short PCM today (fail-closed for anything classified).
@pytest.mark.parametrize("access,pcm_ready,recovers", [
    ({}, False, True),
    ({"access_class": "ACCESS_AMBIGUOUS", "probe_result": "SHARING_VIOLATION", "transient_read": True}, False, True),
    ({"access_class": "ACCESS_AMBIGUOUS", "probe_result": "LOCK_VIOLATION", "transient_read": True}, False, True),
    ({"access_class": "ACCESS_AMBIGUOUS", "probe_result": "ACCESSIBLE", "transient_read": True}, False, True),
    ({"access_class": "TRANSIENT", "transient_read": True}, False, True),
    ({"access_class": "ACCESS_AMBIGUOUS", "probe_result": "ACCESS_DENIED", "transient_read": False}, False, False),
    ({"access_class": "ACCESS_AMBIGUOUS", "probe_result": "UNCLASSIFIED", "transient_read": False}, False, False),
    ({"access_class": "ACCESS_AMBIGUOUS", "probe_result": "NOT_FOUND", "transient_read": False}, False, False),
    ({"access_class": "NOT_FOUND", "transient_read": False}, False, False),
    ({"access_class": "ACCESS_DENIED", "transient_read": False}, False, False),
    ({"access_class": "DISK_FULL", "transient_read": False}, False, False),
    ({"access_class": "UNCLASSIFIED", "transient_read": False}, False, False),
    ({"access_class": "unexpected"}, False, False),
    ({}, True, False),
    ({"access_class": "ACCESS_AMBIGUOUS", "probe_result": "SHARING_VIOLATION", "transient_read": True}, True, False),
])
def test_core_short_pcm_retry_decision(access, pcm_ready, recovers, tmp_path, runtime_dir, fast, monkeypatch):
    src = tmp_path / "lesson.mp3"
    src.write_bytes(b"abc")
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg_path", lambda: sys.executable)
    requests, inferences, events = [], [], []
    error = {"code": "AUDIO_DECODE_INCOMPLETE", "message": "short", "ffmpeg_exit_code": 0,
             "stage": "FFMPEG_READ" if access else "FFMPEG_DECODE", **access}

    def spawn(command, **kwargs):
        request = json.loads(Path(command[2]).read_text("utf-8"))
        requests.append(request["input_path"])
        if len(requests) == 1:
            if pcm_ready:
                (Path(request["output_dir"]) / "pcm.ready").write_text("{}")
            kwargs["stdout"].write(json.dumps(dict(protocol_version=local_whisper.PROTOCOL_VERSION, ok=False,
                                                   status="FAILED", error=error)).encode())
            return SimpleNamespace(wait=lambda timeout: 1)
        inferences.append(request)
        return success_popen([])(command, **kwargs)

    engine = local_whisper.LocalWhisperEngine(runtime_dir, popen=spawn)
    if recovers:
        engine.transcribe(src, CancellationToken(), lambda *e: events.append(e), lambda v: None)
    else:
        with pytest.raises(EngineError) as caught:
            engine.transcribe(src, CancellationToken(), lambda *e: events.append(e), lambda v: None)
        assert caught.value.code == "AUDIO_DECODE_INCOMPLETE" and not caught.value.retryable
    assert len(requests) == len(set(requests)) == (2 if recovers else 1)
    assert len(inferences) == (1 if recovers else 0)
    first = local_events(events, "warning")[0]
    assert first["input_status"] == ("RETRYING" if recovers else "NOT_RETRYABLE")
