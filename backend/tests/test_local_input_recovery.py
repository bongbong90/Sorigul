"""Local input recovery with real MP3/FFmpeg and a synthetic inference boundary."""
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import local_runtime_main as worker
from src.domain.transcription import CancellationToken, CancelRequested, EngineError
from src.engines import local_input, local_whisper
from src.services.output_bundle import OutputBundleWriter
from test_local_and_output import FakeCuda, FakeModel, FakeWhisper, runtime_dir


@pytest.fixture
def fast(monkeypatch, tmp_path):
    monkeypatch.setattr(local_input, "get_app_data_dir", lambda: tmp_path / "app")
    monkeypatch.setattr(local_input, "STABLE_INTERVAL", 0)
    monkeypatch.setattr(local_input, "BACKOFF", (0, 0))


@pytest.fixture
def executable():
    configured = os.environ.get("SORIGUL_TEST_FFMPEG") or shutil.which("ffmpeg")
    if not configured:
        pytest.skip("FFmpeg is required for the real decoder integration tests")
    return Path(configured).resolve()


def audio_file(tmp_path, executable, vbr=False):
    source = tmp_path / "original.mp3"
    subprocess.run([str(executable), "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=4", "-codec:a", "libmp3lame",
                    *(["-q:a", "3"] if vbr else ["-b:a", "96k"]), str(source)], check=True)
    return source


@pytest.mark.parametrize("failures", [0, 1, 2, 3])
def test_recovery_decodes_new_verified_copy_before_inference(
    failures, executable, runtime_dir, tmp_path, monkeypatch, fast
):
    source = audio_file(tmp_path, executable)
    original = source.read_bytes()
    expected = worker.independent_seconds(source)
    requests, events, samples = [], [], []
    model = FakeModel()
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=FakeCuda(False)))
    monkeypatch.setitem(sys.modules, "whisper", FakeWhisper(model))
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg_path", lambda: str(executable))
    decode = worker._load_verified_audio

    def controlled_decode(path, ffmpeg):
        assert path.read_bytes() == original and path != source
        def real_run(cmd, **kwargs):
            assert Path(cmd[0]) == executable
            if len(requests) <= failures:
                cmd = [*cmd[:-1], "-t", "0.3", cmd[-1]]
            proc = subprocess.run(cmd, **kwargs)
            samples.append(len(proc.stdout) // 2)
            return proc
        return decode(path, ffmpeg, run=real_run)

    monkeypatch.setattr(worker, "_load_verified_audio", controlled_decode)

    def spawn(command, stdout, **kwargs):
        request = worker._validate_request(json.loads(Path(command[2]).read_text("utf-8")))
        requests.append(Path(request["input_path"]))
        try:
            response = worker._transcribe(request)
        except worker.AudioDecodeIncomplete as exc:
            response = worker._failure(exc)
        stdout.write(json.dumps(response).encode())
        return SimpleNamespace(wait=lambda timeout: 0 if response["ok"] else 1)

    engine = local_whisper.LocalWhisperEngine(runtime_dir, popen=spawn)
    def transcribe():
        return engine.transcribe(source, CancellationToken(), lambda *e: events.append(e), lambda v: None)
    if failures == 3:
        with pytest.raises(EngineError, match="원본") as caught:
            transcribe()
        assert caught.value.code == "AUDIO_DECODE_INCOMPLETE"
        assert not model.calls
    else:
        result = transcribe()
        assert result.metadata["local_source_identity"][1] == hashlib.sha256(original).hexdigest()
        assert len(model.calls) == 1
        assert len(model.calls[0][0]) == samples[-1]
        assert abs(samples[-1]/16000 - expected) < 0.1
    assert len(requests) == len(set(requests)) == min(failures + 1, 3)
    assert all(count == 4800 for count in samples[:failures])
    assert all(not p.exists() for p in requests)
    assert sum(e[1] == "LocalInput" and "AUDIO_DECODE_INCOMPLETE" in e[2] for e in events) == failures
    assert source.read_bytes() == original


def test_real_vbr_and_self_consistent_short_source(tmp_path, executable):
    source = audio_file(tmp_path, executable, vbr=True)
    _, facts = worker._load_verified_audio(source, executable)
    assert abs(facts["duration_delta"]) < .1
    # No Xing frame count: both readers see only the remaining CBR frames.
    short = tmp_path / "short.mp3"
    subprocess.run([str(executable), "-v", "error", "-i", str(source), "-t", "1.5",
                    "-write_xing", "0", str(short)], check=True)
    complete_bytes = short.read_bytes()
    cut = tmp_path / "physically-cut.mp3"
    cut.write_bytes(complete_bytes[:len(complete_bytes)//2])
    _, facts = worker._load_verified_audio(cut, executable)
    assert 0 < facts["expected_seconds"] < 1 and 0 < facts["decoded_seconds"] < 1
    assert worker.independent_seconds(short) > 1.4


@pytest.mark.parametrize("count,stderr,allowed", [
    (16000, b"", True), (15999, b"", False), (48000, b"", True), (48001, b"", False),
    (32000, b"Duration: 00:55:27.24", True),
    (32000, b"[mp3 @ f] Estimating duration from bitrate", True),
    (32000, b"[in#0/mp3 @ f] Error during demuxing: Permission denied", False),
    (32000, b"No such file or directory", False),
    (32000, b"Invalid data found when processing input", False),
    (0, b"", False),
])
def test_tolerance_and_stderr(count, stderr, allowed, monkeypatch):
    monkeypatch.setattr(worker, "independent_seconds", lambda p: 2.0)
    def decode():
        return worker._load_verified_audio(Path("input.mp3"), sys.executable, run=lambda *a, **kw:
            SimpleNamespace(returncode=0, stdout=b"\0\0"*count, stderr=stderr))
    if allowed:
        assert len(decode()[0]) == count
    else:
        with pytest.raises((worker.AudioDecodeIncomplete, worker.FFmpegDecodeFailed)):
            decode()


def test_odd_pcm_and_invalid_length(monkeypatch, tmp_path):
    with pytest.raises(worker.DurationUnavailable):
        worker.independent_seconds(tmp_path / "missing")
    monkeypatch.setattr(worker, "independent_seconds", lambda p: 1.0)
    with pytest.raises(worker.AudioDecodeIncomplete):
        worker._load_verified_audio(tmp_path, sys.executable, run=lambda *a, **kw:
            SimpleNamespace(returncode=0, stdout=b"\0"*32001, stderr=b""))


def test_same_size_mtime_replacement_blocks_retry_and_promotion(tmp_path, fast):
    token = CancellationToken()
    src = tmp_path / "one.mp3"
    src.write_bytes(b"123")
    end = time.monotonic()+60
    identity = local_input.prepare(src, tmp_path/"input.mp3", None, token, end)
    old = src.stat()
    src.write_bytes(b"abc")
    os.utime(src, ns=(old.st_atime_ns, old.st_mtime_ns))
    with pytest.raises(EngineError) as changed:
        local_input.prepare(src, tmp_path/"next.mp3", identity, token, end)
    assert changed.value.code == "SOURCE_CHANGED" and not changed.value.retryable
    from src.domain.transcription import TranscriptionResult
    result = TranscriptionResult.from_engine_payload({"text":"old","segments":[{"start":0,"end":1,"text":"old"}]})
    writer = OutputBundleWriter()
    paths = writer.commit(src, result)
    before = {k:p.read_bytes() for k,p in paths.as_dict().items()}
    with pytest.raises(EngineError, match="오디오"):
        writer.commit(src, result, before_promotion=lambda: local_input.verify(src, identity, token, end))
    assert before == {k:p.read_bytes() for k,p in paths.as_dict().items()}


def test_delayed_cleanup_skips_active_and_unknown_files(tmp_path, fast, monkeypatch):
    root = tmp_path/"app"/"local-input"
    events = []
    actual = local_input.cleanup
    with local_input.attempt(lambda *e: events.append(e)) as staging:
        staging.write_bytes(b"abc")
        local_input.sweep(root)
        assert staging.exists()
        monkeypatch.setattr(local_input, "cleanup", lambda p: False)
    assert events and staging.exists()
    monkeypatch.setattr(local_input, "cleanup", actual)
    unrelated = staging.parent/"unrelated"
    unrelated.touch()
    local_input.sweep(root)
    assert unrelated.exists() and staging.exists()
    unrelated.unlink()
    local_input.sweep(root)
    assert not staging.parent.exists()


def test_space_error_and_cancel(tmp_path, monkeypatch, fast):
    token = CancellationToken()
    src = tmp_path/"src.mp3"
    src.write_bytes(b"123")
    dest = tmp_path/"stage"
    monkeypatch.setattr(shutil, "disk_usage", lambda d: SimpleNamespace(free=2))
    with pytest.raises(EngineError) as full:
        local_input.prepare(src, dest, None, token, time.monotonic()+20)
    assert full.value.code == "INPUT_DISK_FULL" and not full.value.retryable
    assert not local_input.access_error(PermissionError(errno.EACCES, "access denied")).retryable
    assert local_input.access_error(OSError(errno.EBUSY, "busy")).retryable
    token.request_cancel()
    with pytest.raises(CancelRequested):
        local_input.wait(15, token, time.monotonic()+20)
    assert not dest.exists()


@pytest.mark.parametrize("interference", ["stabilizes", "copy_change", "copy_cancel", "hash_cancel", "corrupt_copy"])
def test_preparation_rechecks_bytes_and_observes_cancel(tmp_path, fast, monkeypatch, interference):
    source = tmp_path / "source.mp3"
    source.write_bytes(b"a"*8192)
    token = CancellationToken()
    deadline = time.monotonic()+5
    count = 0
    original_wait = local_input.wait
    original_digest = local_input.digest
    def wait(*args):
        nonlocal count
        count += 1
        if interference == "stabilizes" and count == 1:
            source.write_bytes(b"ready")
        original_wait(*args)
    def digest(stream, token, deadline, target=None):
        if interference == "copy_cancel" and target is not None:
            token.request_cancel()
        if interference == "hash_cancel" and target is None:
            token.request_cancel()
        result = original_digest(stream, token, deadline, target)
        if interference == "copy_change" and target is not None:
            source.write_bytes(b"modified")
        if interference == "corrupt_copy" and target is not None:
            target.seek(0)
            target.write(b"x")
        return result
    monkeypatch.setattr(local_input, "wait", wait)
    monkeypatch.setattr(local_input, "digest", digest)
    with local_input.attempt(lambda *a: None) as dest:
        if interference == "stabilizes":
            identity = local_input.prepare(source, dest, None, token, deadline)
            assert count >= 2 and dest.read_bytes() == b"ready"
            assert identity[1] == hashlib.sha256(b"ready").hexdigest()
        elif interference.endswith("cancel"):
            with pytest.raises(CancelRequested):
                local_input.prepare(source, dest, None, token, deadline)
        else:
            with pytest.raises(EngineError) as err:
                local_input.prepare(source, dest, None, token, deadline)
            assert err.value.retryable
    assert not dest.exists()


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_sweep_preserves_reparse_target(tmp_path, fast, kind):
    root = tmp_path/"app"/"local-input"
    key = "a"*32
    entry = root/("attempt-123-"+key)
    root.mkdir(parents=True)
    target = tmp_path/"private"
    target.mkdir()
    source = target/"input.mp3"
    source.write_bytes(b"keep")
    (target/"owner").write_text(key)
    try:
        if kind == "directory":
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(target), str(entry))
            else:
                entry.symlink_to(target, target_is_directory=True)
        else:
            entry.mkdir()
            (entry/"owner").write_text(key)
            (entry/"input.mp3").symlink_to(source)
    except OSError as exc:
        pytest.skip(f"OS link creation unavailable ({exc.errno})")
    local_input.sweep(root)
    assert source.read_bytes() == b"keep" and entry.exists()


@pytest.mark.parametrize("number", [float("nan"), float("inf"), -1, 0])
def test_independent_duration_fails_closed(monkeypatch, number, tmp_path):
    import mutagen.mp3
    monkeypatch.setattr(mutagen.mp3, "MP3", lambda p: SimpleNamespace(info=SimpleNamespace(length=number)))
    with pytest.raises(worker.DurationUnavailable):
        worker.independent_seconds(tmp_path/"unused")


def test_worker_validates_request_paths_and_protocol(tmp_path, fast, executable):
    output = tmp_path/"out"
    output.mkdir()
    with local_input.attempt(lambda *e: None) as staged:
        staged.write_bytes(b"synthetic")
        request = dict(protocol_version=local_whisper.PROTOCOL_VERSION, action="transcribe",
                       model="medium", options=local_whisper.LocalWhisperEngine.TRANSCRIBE_OPTIONS,
                       input_path=str(staged), output_dir=str(output), ffmpeg_path=str(executable))
        assert worker._validate_request(request) == request
        for field, value in (("protocol_version", 1), ("ffmpeg_path", "ffmpeg"),
                             ("ffmpeg_path", str(tmp_path/"wrong")), ("input_path", str(output))):
            with pytest.raises(ValueError):
                worker._validate_request(dict(request, **{field:value}))
        with pytest.raises(ValueError):
            worker._validate_request({k:v for k,v in request.items() if k != "ffmpeg_path"})


@pytest.mark.parametrize("stage", ["waiting", "ready"])
def test_input_deadline_does_not_cut_off_inference(stage, runtime_dir, tmp_path, monkeypatch, fast):
    from test_local_and_output import FakeProcess, success_popen
    source = tmp_path/"input.mp3"
    source.touch()
    engine = local_whisper.LocalWhisperEngine(runtime_dir)
    captured = []
    class Process(FakeProcess):
        def wait(self, timeout):
            self.waits += 1
            if self.waits == 1:
                raise subprocess.TimeoutExpired("worker", timeout)
            return 0
    proc = Process()
    def spawn(command, **kwargs):
        success_popen(captured, process=proc)(command, **kwargs)
        if stage == "ready":
            (Path(captured[0]["output_dir"])/"pcm.ready").touch()
        return proc
    engine._popen = spawn
    engine._reap = lambda process: process.terminate()
    def run():
        return engine._worker(source, Path(sys.executable), engine._runtime(), CancellationToken(),
                              lambda *args: None, time.monotonic()-1)
    if stage == "ready":
        assert run().text == "안녕하세요"
    else:
        with pytest.raises(EngineError) as exc:
            run()
        assert exc.value.code == "INPUT_TIMEOUT" and proc.terminated


def test_source_replacement_rejects_old_cached_bundle_and_continues(tmp_path, fast):
    from src.services.transcription_integrity import BundleIntegrityChecker, IntegrityCache, IntegrityReport, IntegrityStatus
    from test_transcription_integrity import ScriptedEngine, run_job, result_of, seg
    checker = BundleIntegrityChecker(cache=IntegrityCache(tmp_path/"cache"))
    valid = IntegrityReport(IntegrityStatus.VALID)
    checker.validator = SimpleNamespace(evaluate=lambda *args, **kwargs: valid)
    src = tmp_path/"one.mp3"
    src.write_bytes(b"original")
    other = tmp_path/"two.mp3"
    other.write_bytes(b"other")
    result = result_of([seg(0, 1, "original")])
    bundle = OutputBundleWriter().commit(src, result)
    old = {k:p.read_bytes() for k,p in bundle.as_dict().items()}
    checker.record(src, valid)
    def replace(token):
        identity = local_input.prepare(src, tmp_path/"staged.mp3", None, token, time.monotonic()+10)
        result.metadata["local_source_identity"] = identity
        stamp = src.stat()
        src.write_bytes(b"replaced")
        os.utime(src, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return result
    engine = ScriptedEngine({src.name:replace, other.name:result_of([seg(0, 1, "other")])})
    notified = []
    job = run_job(tmp_path, tmp_path, [src.stem, other.stem], engine, force=True, notified=notified, checker=checker)
    assert job.files == {src.stem:"FAILED", other.stem:"DONE"} and notified == [other.stem]
    assert all(p.read_bytes() == old[k] for k,p in bundle.as_dict().items())
    assert checker.check(src).code == "SOURCE_CHANGED"


@pytest.mark.parametrize("situation", ["busy", "denied", "replaced", "cancel-backoff", "inference"])
def test_core_retries_only_proven_transient_input(tmp_path, runtime_dir, fast, monkeypatch, situation):
    from test_local_and_output import success_popen
    src = tmp_path/"lesson.mp3"
    src.write_bytes(b"abc")
    token = CancellationToken()
    copied, requests = [], []
    original_prepare = local_input.prepare
    def prepare(source, dest, known, token, deadline):
        copied.append(dest)
        if len(copied) == 1 and situation in {"busy", "denied", "cancel-backoff"}:
            if situation == "denied":
                raise PermissionError(errno.EACCES, "denied")
            raise OSError(errno.EBUSY, "busy")
        return original_prepare(source, dest, known, token, deadline)
    monkeypatch.setattr(local_input, "prepare", prepare)
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg_path", lambda: sys.executable)
    def event(level, category, message):
        if category == "LocalInput" and level == "warning":
            if situation == "cancel-backoff":
                token.request_cancel()
            if situation == "replaced":
                st = src.stat()
                src.write_bytes(b"new")
                os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    def spawn(command, **kwargs):
        if situation in {"inference", "replaced"}:
            req = json.loads(Path(command[2]).read_text("utf-8"))
            requests.append(req)
            if situation == "inference":
                (Path(req["output_dir"])/"pcm.ready").write_text("{}")
            error = {"code":"AUDIO_DECODE_INCOMPLETE", "message":"short"}
            kwargs["stdout"].write(json.dumps(dict(protocol_version=local_whisper.PROTOCOL_VERSION, ok=False,
                                                   status="FAILED", error=error)).encode())
            return SimpleNamespace(wait=lambda timeout:1)
        return success_popen(requests)(command, **kwargs)
    engine = local_whisper.LocalWhisperEngine(runtime_dir, popen=spawn)
    def run():
        return engine.transcribe(src, token, event, lambda v:None)
    if situation == "busy":
        run()
        assert len(set(copied)) == 2 and len(requests) == 1
    elif situation == "cancel-backoff":
        with pytest.raises(CancelRequested):
            run()
        assert len(copied) == 1 and not requests
    else:
        with pytest.raises(EngineError) as caught:
            run()
        assert not caught.value.retryable
        assert len(requests) == (0 if situation == "denied" else 1)
        if situation == "replaced":
            assert caught.value.code == "SOURCE_CHANGED"
    assert all(not path.exists() for path in copied)
