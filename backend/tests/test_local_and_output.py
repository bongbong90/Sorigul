import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import local_runtime_main
from src.domain.models import FileStatus
from src.engines import local_whisper
from src.domain.transcription import (
    CancellationToken,
    CancelRequested,
    EngineError,
    StopRequested,
    TranscriptionResult,
)
from src.engines.local_whisper import (
    EXPECTED_CUDA,
    PROTOCOL_VERSION,
    RUNTIME_TYPE,
    RUNTIME_VERSION,
    TORCH_REQUIREMENT,
    LocalWhisperEngine,
    verify_runtime,
)
from src.services.output_bundle import BundlePaths, OutputBundleValidator, OutputBundleWriter
from src.services.job_manager import JobManager
from src.services.transcription_runner import TranscriptionRunner


@pytest.fixture(autouse=True)
def quick_local_inputs(monkeypatch, tmp_path):
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.touch()
    ffmpeg.chmod(0o700)
    monkeypatch.setattr(local_whisper.local_input, "STABLE_INTERVAL", 0)
    monkeypatch.setattr(local_whisper, "resolve_ffmpeg_path", lambda: str(ffmpeg))


def quiet_event(*_args):
    pass


def quiet_progress(_progress):
    pass


@pytest.fixture
def runtime_dir(tmp_path):
    root = tmp_path / "runtime" / "local-whisper" / "v1"
    root.mkdir(parents=True)
    executable = root / "sorigul-local-whisper.exe"
    executable.write_bytes(b"fake-worker")
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    manifest = {
        "runtime_type": RUNTIME_TYPE,
        "runtime_version": RUNTIME_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "torch_requirement": TORCH_REQUIREMENT,
        "expected_cuda": EXPECTED_CUDA,
        "worker_sha256": digest,
        "artifact_sha256": digest,
        "source_head": "a" * 40,
        "tracked_tree_clean": True,
    }
    (root / "runtime-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.mark.parametrize("failure", [None, "pairing", "hash", "missing"])
def test_settings_runtime_probe_never_starts_worker(runtime_dir, failure, monkeypatch):
    def forbidden_spawn(*args, **kwargs):
        raise AssertionError("Settings status must never start a worker")

    if failure == "hash":
        (runtime_dir / "sorigul-local-whisper.exe").write_bytes(b"corrupted synthetic worker")
    elif failure == "missing":
        (runtime_dir / "runtime-manifest.json").unlink()
    engine = LocalWhisperEngine(runtime_dir, core_source_head=("b" if failure == "pairing" else "a") * 40, popen=forbidden_spawn)
    result = engine.runtime_status()
    assert result["available"] is (failure is None)
    assert result["code"] == {None: None, "pairing": "LOCAL_RUNTIME_PROVENANCE_MISMATCH", "hash": "LOCAL_RUNTIME_INVALID", "missing": "LOCAL_RUNTIME_MISSING"}[failure]
    assert str(runtime_dir) not in result["message"]
    from src.api import routes
    monkeypatch.setattr(routes.engine_resolver, "_local", engine)
    assert routes.local_runtime_status() == result


class FakeProcess:
    def __init__(self, returncode=0, *, on_first_wait=None, always_timeout=False):
        self.returncode = returncode
        self.pid = 1234
        self.on_first_wait = on_first_wait
        self.always_timeout = always_timeout
        self.waits = 0
        self.terminated = False
        self.killed = False

    def wait(self, timeout):
        self.waits += 1
        if self.waits == 1 and self.on_first_wait is not None:
            self.on_first_wait()
        if self.always_timeout or (self.on_first_wait is not None and not self.terminated):
            raise subprocess.TimeoutExpired("worker", timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def success_popen(captured, *, mutate_outputs=None, response_mutator=None, process=None):
    def factory(command, **kwargs):
        request = json.loads(Path(command[2]).read_text(encoding="utf-8"))
        captured.append(request)
        output_dir = Path(request["output_dir"])
        source = Path(request["input_path"])
        result = TranscriptionResult.from_engine_payload(
            {
                "text": "안녕하세요",
                "segments": [{"start": 0, "end": 1.25, "text": "안녕하세요"}],
                "language": "ko",
            }
        )
        paths = OutputBundleWriter().commit(output_dir / source.name, result)
        if mutate_outputs is not None:
            mutate_outputs(paths)
        response = {
            "protocol_version": PROTOCOL_VERSION,
            "ok": True,
            "status": "DONE",
            "device": "cuda",
            "audio": {"expected_seconds": 1.25, "decoded_seconds": 1.25, "sample_count": 20000},
            "outputs": {key: str(value) for key, value in paths.as_dict().items()},
            "error": None,
        }
        if response_mutator is not None:
            response_mutator(response)
        kwargs["stdout"].write(json.dumps(response).encode("utf-8"))
        return process or FakeProcess()

    return factory


def reap_fake(process):
    process.terminate()
    process.wait(timeout=10)


def test_runtime_manifest_missing_invalid_version_and_hash_fail_closed(tmp_path, runtime_dir):
    with pytest.raises(EngineError) as missing:
        verify_runtime(tmp_path / "missing")
    assert missing.value.code == "LOCAL_RUNTIME_MISSING"

    manifest_path = runtime_dir / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["protocol_version"] = 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(EngineError) as version:
        verify_runtime(runtime_dir)
    assert version.value.code == "LOCAL_RUNTIME_VERSION_MISMATCH"

    manifest["protocol_version"] = PROTOCOL_VERSION
    manifest["worker_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(EngineError) as invalid:
        verify_runtime(runtime_dir)
    assert invalid.value.code == "LOCAL_RUNTIME_INVALID"


def test_runtime_manifest_provenance_is_required_and_must_match(runtime_dir):
    manifest_path = runtime_dir / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    manifest.pop("source_head")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(EngineError) as missing:
        verify_runtime(runtime_dir)
    assert missing.value.code == "LOCAL_RUNTIME_INVALID"

    manifest["source_head"] = "a" * 40
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(EngineError) as mismatch:
        verify_runtime(runtime_dir, expected_source_head="b" * 40)
    assert mismatch.value.code == "LOCAL_RUNTIME_PROVENANCE_MISMATCH"


@pytest.mark.parametrize(
    "field,wrong_value",
    [
        ("runtime_type", "other-runtime"),
        ("torch_requirement", "torch==2.13.0+cpu"),
        ("expected_cuda", "12.0"),
    ],
)
@pytest.mark.parametrize("shape", ["missing", "wrong", "object", "array"])
def test_runtime_local_identity_requires_exact_scalar_strings(runtime_dir, field, wrong_value, shape):
    manifest_path = runtime_dir / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    exact_value = manifest.pop(field)
    if shape == "wrong":
        manifest[field] = wrong_value
    elif shape == "object":
        manifest[field] = {"value": exact_value}
    elif shape == "array":
        manifest[field] = [exact_value]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(EngineError) as caught:
        verify_runtime(runtime_dir)

    assert caught.value.code == "LOCAL_RUNTIME_INVALID"
    assert caught.value.technical_detail == f"invalid {field}"


@pytest.mark.parametrize(
    "field,value",
    [
        ("runtime_version", 2),
        ("runtime_version", None),
        ("runtime_version", "1"),
        ("runtime_version", True),
        ("protocol_version", None),
        ("protocol_version", "1"),
        ("protocol_version", True),
    ],
)
def test_runtime_versions_require_supported_integer_identity(runtime_dir, field, value):
    manifest_path = runtime_dir / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if value is None:
        manifest.pop(field)
    else:
        manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(EngineError) as caught:
        verify_runtime(runtime_dir)

    assert caught.value.code == "LOCAL_RUNTIME_VERSION_MISMATCH"


@pytest.mark.parametrize("value", [None, False, "true", 1])
def test_runtime_tracked_provenance_requires_clean_boolean(runtime_dir, value):
    manifest_path = runtime_dir / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if value is None:
        manifest.pop("tracked_tree_clean")
    else:
        manifest["tracked_tree_clean"] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(EngineError) as caught:
        verify_runtime(runtime_dir)

    assert caught.value.code == "LOCAL_RUNTIME_INVALID"
    assert caught.value.technical_detail == "invalid runtime source provenance"


@pytest.mark.parametrize("value", [None, "0" * 64])
def test_runtime_artifact_hash_is_required_and_must_match(runtime_dir, value):
    manifest_path = runtime_dir / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if value is None:
        manifest.pop("artifact_sha256")
    else:
        manifest["artifact_sha256"] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(EngineError) as caught:
        verify_runtime(runtime_dir)

    assert caught.value.code == "LOCAL_RUNTIME_INVALID"


def test_runtime_exact_local_identity_accepts_matching_core_provenance(runtime_dir):
    manifest = json.loads((runtime_dir / "runtime-manifest.json").read_text(encoding="utf-8"))
    assert manifest["torch_requirement"] == "torch==2.13.0+cu130"
    assert manifest["expected_cuda"] == "13.0"

    verified = verify_runtime(runtime_dir, expected_source_head="a" * 40)

    assert verified.executable == runtime_dir / "sorigul-local-whisper.exe"
    assert verified.source_head == "a" * 40


def test_local_worker_protocol_preserves_fixed_options_and_result(runtime_dir, tmp_path):
    captured = []
    source = tmp_path / "전사자료" / "개념완성_민법_8주차_4강.mp3"
    source.parent.mkdir()
    source.touch()
    engine = LocalWhisperEngine(runtime_dir, popen=success_popen(captured))

    result = engine.transcribe(source, CancellationToken(), quiet_event, quiet_progress)

    assert result.text == "안녕하세요"
    assert Path(captured[0]["input_path"]) != source
    assert captured == [
        {
            "protocol_version": PROTOCOL_VERSION,
            "action": "transcribe",
            "input_path": captured[0]["input_path"],
            "ffmpeg_path": str(tmp_path / "ffmpeg.exe"),
            "output_dir": captured[0]["output_dir"],
            "model": "medium",
            "options": LocalWhisperEngine.TRANSCRIBE_OPTIONS,
        }
    ]
    assert not Path(captured[0]["output_dir"]).exists(), "temporary worker outputs are cleaned"


def test_worker_failure_and_malformed_response_are_normalized(runtime_dir, tmp_path):
    source = tmp_path / "lecture.mp3"
    source.touch()

    def failed_popen(_command, **kwargs):
        kwargs["stderr"].write(b"diagnostic only")
        return FakeProcess(returncode=7)

    with pytest.raises(EngineError) as failed:
        LocalWhisperEngine(runtime_dir, popen=failed_popen).transcribe(
            source, CancellationToken(), quiet_event, quiet_progress
        )
    assert failed.value.code == "LOCAL_RUNTIME_ERROR"
    assert "diagnostic only" in failed.value.technical_detail

    def malformed_popen(_command, **kwargs):
        kwargs["stdout"].write(b"not-json")
        return FakeProcess()

    with pytest.raises(EngineError) as malformed:
        LocalWhisperEngine(runtime_dir, popen=malformed_popen).transcribe(
            source, CancellationToken(), quiet_event, quiet_progress
        )
    assert malformed.value.code == "LOCAL_RUNTIME_RESPONSE_INVALID"


def test_worker_timeout_reaps_child(runtime_dir, tmp_path):
    (tmp_path / "lecture.mp3").touch()
    process = FakeProcess(always_timeout=False, on_first_wait=lambda: None)
    clocks = iter((0.0, 2.0))

    def popen(_command, **_kwargs):
        return process

    with pytest.raises(EngineError) as caught:
        LocalWhisperEngine(
            runtime_dir,
            popen=popen,
            timeout_seconds=1,
            clock=lambda: next(clocks),
            reap=reap_fake,
        ).transcribe(tmp_path / "lecture.mp3", CancellationToken(), quiet_event, quiet_progress)
    assert caught.value.code == "LOCAL_RUNTIME_TIMEOUT"
    assert process.terminated is True


def test_worker_cleanup_failure_is_explicit_and_fatal(monkeypatch):
    process = FakeProcess(always_timeout=True)
    monkeypatch.setattr(
        local_whisper.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1),
    )

    with pytest.raises(EngineError) as caught:
        local_whisper._reap(process)

    assert caught.value.code == "LOCAL_RUNTIME_PROCESS_CLEANUP_FAILED"
    assert caught.value.fatal is True
    assert process.terminated is True
    assert process.killed is True


@pytest.mark.parametrize("cancel", [False, True], ids=["stop", "cancel"])
def test_worker_stop_cancel_reaps_child_before_acknowledgement(runtime_dir, tmp_path, cancel):
    token = CancellationToken()
    (tmp_path / "lecture.mp3").touch()
    request = token.request_cancel if cancel else token.request_stop
    process = FakeProcess(on_first_wait=request)

    with pytest.raises(CancelRequested if cancel else StopRequested):
        LocalWhisperEngine(
            runtime_dir,
            popen=lambda *_args, **_kwargs: process,
            reap=reap_fake,
        ).transcribe(
            tmp_path / "lecture.mp3", token, quiet_event, quiet_progress
        )
    assert process.terminated is True


def test_worker_output_verification_rejects_missing_txt(runtime_dir, tmp_path):
    source = tmp_path / "lecture.mp3"
    source.touch()
    popen = success_popen([], mutate_outputs=lambda paths: paths.txt.unlink())
    with pytest.raises(EngineError) as caught:
        LocalWhisperEngine(runtime_dir, popen=popen).transcribe(
            source, CancellationToken(), quiet_event, quiet_progress
        )
    assert caught.value.code == "TXT_INVALID"


class FakeCuda:
    def __init__(self, available, total_memory=8 * 1024**3, property_error=None):
        self.available = available
        self.total_memory = total_memory
        self.property_error = property_error

    def is_available(self):
        return self.available

    def get_device_name(self, _index):
        return "Test GPU"

    def get_device_properties(self, _index):
        if self.property_error is not None:
            raise self.property_error
        return SimpleNamespace(total_memory=self.total_memory)


class FakeModel:
    def __init__(self, failure=None):
        self.failure = failure
        self.calls = []

    def transcribe(self, path, **options):
        self.calls.append((path, options))
        if self.failure is not None:
            failure = self.failure
            self.failure = None
            raise failure
        return {"text": "안녕하세요", "segments": []}


def _synthetic_decode(path, ffmpeg):
    """Stands in for the worker's verified ffmpeg decode (tested separately in
    test_transcription_integrity.py); the fake model then receives the path."""
    return str(path), {"decoded_seconds": 1.25, "header_seconds": None}


class FakeWhisper:
    def __init__(self, model, fail_cuda=False):
        self.model = model
        self.fail_cuda = fail_cuda
        self.loads = []

    def load_model(self, name, device):
        self.loads.append((name, device))
        if device == "cuda" and self.fail_cuda:
            raise RuntimeError("CUDA initialization failed")
        return self.model


def test_runtime_worker_keeps_cuda_cpu_and_fp16_fallbacks(tmp_path, monkeypatch):
    monkeypatch.setattr(local_runtime_main, "_load_verified_audio", _synthetic_decode)
    source = tmp_path / "lecture.mp3"
    source.touch()
    output = tmp_path / "output"
    output.mkdir()
    model = FakeModel(failure=RuntimeError("float16 operation failed"))
    whisper = FakeWhisper(model)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=FakeCuda(True)))
    monkeypatch.setitem(sys.modules, "whisper", whisper)
    request = {
        "input_path": str(source),
        "ffmpeg_path": sys.executable,
        "output_dir": str(output),
        "options": dict(LocalWhisperEngine.TRANSCRIBE_OPTIONS),
    }

    response = local_runtime_main._transcribe(request)

    assert response["device"] == "cuda"
    assert whisper.loads == [("medium", "cuda")]
    assert [call[1]["fp16"] for call in model.calls] == [True, False]

    cpu_output = tmp_path / "cpu-output"
    cpu_output.mkdir()
    cpu_model = FakeModel()
    cpu_whisper = FakeWhisper(cpu_model, fail_cuda=True)
    monkeypatch.setitem(sys.modules, "whisper", cpu_whisper)
    request["output_dir"] = str(cpu_output)
    cpu_response = local_runtime_main._transcribe(request)
    assert cpu_response["device"] == "cpu"
    assert cpu_whisper.loads == [("medium", "cuda"), ("medium", "cpu")]
    assert cpu_model.calls[0][1]["fp16"] is False


@pytest.mark.parametrize(
    "cuda,device,expected",
    [
        (FakeCuda(True, 8 * 1024**3), "cuda", True),
        (FakeCuda(True, 4 * 1024**3), "cuda", False),
        (FakeCuda(True, property_error=RuntimeError("query failed")), "cuda", False),
        (FakeCuda(False), "cpu", False),
        (FakeCuda(True, 8 * 1024**3), "cpu", False),
    ],
    ids=("cuda-8g", "cuda-4g", "property-error", "cuda-unavailable", "cpu-model"),
)
def test_runtime_fp16_policy_uses_selected_device_and_vram(cuda, device, expected):
    assert local_runtime_main._detect_fp16(SimpleNamespace(cuda=cuda), device) is expected


@pytest.mark.parametrize(
    "message",
    ("CUDA kernel failed", "out of memory", "cuDNN error", "not implemented for 'half'"),
)
def test_runtime_fp16_retryable_markers(message):
    assert local_runtime_main._is_fp16_retryable_error(RuntimeError(message)) is True


@pytest.mark.parametrize(
    "failure",
    (
        FileNotFoundError("CUDA input file missing"),
        PermissionError("fp16 permission denied"),
        IsADirectoryError("half path is a directory"),
    ),
)
def test_runtime_file_errors_are_not_retried_as_fp16(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(local_runtime_main, "_load_verified_audio", _synthetic_decode)
    source = tmp_path / "lecture.mp3"
    source.touch()
    output = tmp_path / "output"
    output.mkdir()
    model = FakeModel(failure=failure)
    whisper = FakeWhisper(model)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=FakeCuda(True)))
    monkeypatch.setitem(sys.modules, "whisper", whisper)

    with pytest.raises(type(failure)):
        local_runtime_main._transcribe(
            {
                "input_path": str(source),
                "ffmpeg_path": sys.executable,
                "output_dir": str(output),
                "options": dict(LocalWhisperEngine.TRANSCRIBE_OPTIONS),
            }
        )

    assert len(model.calls) == 1
    assert model.calls[0][1] == {
        "language": "ko",
        "task": "transcribe",
        "temperature": 0,
        "beam_size": 5,
        "best_of": 5,
        "patience": 1.0,
        "condition_on_previous_text": False,
        "fp16": True,
    }


def test_worker_failure_protocol_uses_stdout_without_traceback(monkeypatch):
    stdout = local_runtime_main.sys.stdout
    stderr = local_runtime_main.sys.stderr
    stdout_bytes = io.BytesIO()
    fake_stdout = io.TextIOWrapper(stdout_bytes, encoding="cp949", errors="strict")
    fake_stderr = io.StringIO()
    fake_stdin = io.StringIO("not-json")
    monkeypatch.setattr(local_runtime_main.sys, "stdout", fake_stdout)
    monkeypatch.setattr(local_runtime_main.sys, "stderr", fake_stderr)
    monkeypatch.setattr(local_runtime_main.sys, "stdin", fake_stdin)
    try:
        assert local_runtime_main.main([]) == 1
    finally:
        local_runtime_main.sys.stdout = stdout
        local_runtime_main.sys.stderr = stderr

    text = stdout_bytes.getvalue().decode("utf-8", errors="strict")
    response = json.loads(text)
    assert response["status"] == "FAILED"
    assert response["error"]["code"] == "LOCAL_RUNTIME_ERROR"
    assert "Traceback" not in text
    assert fake_stderr.getvalue() == ""


@pytest.mark.parametrize("encoding", ["cp949", "ascii", "utf-8"])
@pytest.mark.parametrize("failed", [False, True], ids=["done", "failed"])
def test_self_test_response_uses_utf8_byte_protocol(monkeypatch, encoding, failed):
    stdout_bytes = io.BytesIO()
    stdout = io.TextIOWrapper(stdout_bytes, encoding=encoding, errors="strict")
    monkeypatch.setattr(sys, "stdout", stdout)

    def self_test():
        if failed:
            raise ValueError("CUDA 확인 실패 🧪")
        return {
            "protocol_version": PROTOCOL_VERSION,
            "ok": True,
            "status": "DONE",
            "device": "cuda",
            "outputs": {},
            "error": None,
        }

    monkeypatch.setattr(local_runtime_main, "_self_test", self_test)

    assert local_runtime_main.main(["--self-test"]) == (1 if failed else 0)

    text = local_whisper._stdout_text(io.BytesIO(stdout_bytes.getvalue()))
    response = LocalWhisperEngine._parse_response(text)
    assert response["status"] == ("FAILED" if failed else "DONE")
    assert text.endswith("\n") and len(text.splitlines()) == 1
    if failed:
        assert response["error"]["message"] == "CUDA 확인 실패 🧪"


@pytest.mark.parametrize(
    "invalid_bytes",
    [json.dumps({"error": "전사 실패"}, ensure_ascii=False).encode("cp949"), b"\xff"],
    ids=["cp949-json", "malformed-utf8"],
)
def test_core_stdout_protocol_still_rejects_non_utf8(invalid_bytes):
    with pytest.raises(EngineError) as caught:
        local_whisper._stdout_text(io.BytesIO(invalid_bytes))
    assert caught.value.code == "LOCAL_RUNTIME_RESPONSE_INVALID"
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)


@pytest.fixture
def utf8_worker_child(tmp_path):
    """Real worker entrypoint; only model inference is synthetic (no GPU/cache)."""
    script = tmp_path / "synthetic_worker.py"
    script.write_text(
        '''import sys
from types import SimpleNamespace

mode = sys.argv.pop(1)
print("stdout_encoding=" + sys.stdout.encoding, file=sys.stderr, flush=True)

class Model:
    def transcribe(self, path, **options):
        print("inference diagnostic", flush=True)
        if mode == "failed":
            raise ValueError("전사 실패: " + path + " 🧪")
        return {
            "text": "안녕하세요",
            "segments": [{"start": 0, "end": 1.25, "text": "안녕하세요"}],
            "language": "ko",
        }

sys.modules["torch"] = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
sys.modules["whisper"] = SimpleNamespace(load_model=lambda *args, **kwargs: Model())
import src.local_runtime_main as worker
# Synthetic decode, like the synthetic inference above: the model receives the
# path, and the decoded-length facts are fixed (real decode: integrity tests).
worker._load_verified_audio = lambda path, ffmpeg: (str(path), {"decoded_seconds": 1.25, "expected_seconds": 1.25, "sample_count": 20000, "header_seconds": None})
from src.local_runtime_main import main
raise SystemExit(main())
''',
        encoding="utf-8",
    )

    def command(request_args, *, mode="done", encoding="cp949"):
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = encoding + ":strict"
        environment["PYTHONUTF8"] = "0"
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        return [sys.executable, str(script), mode, *request_args], environment

    return command


PROTOCOL_SOURCE_PATHS = (
    "lecture.mp3",
    "전사자료/민법.mp3",
    "한글 폴더/민법 1강.mp3",
    "유니코드 🧪/강의 🧪.mp3",
)


@pytest.mark.parametrize("source_name", PROTOCOL_SOURCE_PATHS)
@pytest.mark.parametrize("encoding", ["cp949", "ascii", "utf-8"])
@pytest.mark.parametrize("mode", ["done", "failed"])
def test_worker_child_stdout_is_strict_utf8(
    tmp_path, utf8_worker_child, source_name, encoding, mode
):
    data_root = tmp_path / source_name
    source = data_root / ("Sorigul" if os.name == "nt" else ".config/Sorigul") / "local-input" / ("attempt-1-" + "a"*32) / "input.mp3"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.touch()
    output = tmp_path / "결과 폴더"
    output.mkdir()
    request = {
        "protocol_version": PROTOCOL_VERSION,
        "action": "transcribe",
        "input_path": str(source),
        "ffmpeg_path": str(tmp_path / "ffmpeg.exe"),
        "output_dir": str(output),
        "model": "medium",
        "options": dict(LocalWhisperEngine.TRANSCRIBE_OPTIONS),
    }
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    command, environment = utf8_worker_child(
        ["--request", str(request_path)], mode=mode, encoding=encoding
    )
    environment.update(LOCALAPPDATA=str(data_root), HOME=str(data_root))

    child = subprocess.run(command, env=environment, capture_output=True, timeout=20)

    assert child.returncode == (0 if mode == "done" else 1), child.stderr
    assert f"stdout_encoding={encoding}".encode("ascii") in child.stderr
    # Decode actual OS-pipe bytes, then exercise the unchanged Core consumer.
    text = child.stdout.decode("utf-8", errors="strict")
    assert local_whisper._stdout_text(io.BytesIO(child.stdout)) == text
    assert text.endswith("\n") and len(text.splitlines()) == 1
    assert "\\u" not in text, "non-ASCII JSON must not be escaped to hide encoding bugs"
    assert "inference diagnostic" not in text
    assert b"inference diagnostic" in child.stderr
    assert b"Traceback" not in child.stderr
    response = LocalWhisperEngine._parse_response(text)
    assert response["status"] == ("DONE" if mode == "done" else "FAILED")
    assert response["ok"] is (mode == "done")
    if mode == "done":
        expected = {key: str(output / f"{source.stem}.{key}") for key in ("txt", "json", "srt")}
        assert response["outputs"] == expected
        result = LocalWhisperEngine._result_from_outputs(response, output, source.stem)
        assert result.text == "안녕하세요"
    else:
        assert response["error"]["code"] == "LOCAL_RUNTIME_ERROR"
        assert response["error"]["message"] == f"전사 실패: {source} 🧪"
        assert list(output.iterdir()) == [output / "pcm.ready"]


@pytest.mark.parametrize("source_name", PROTOCOL_SOURCE_PATHS)
def test_synthetic_local_job_with_cp949_child_finishes_done(
    tmp_path, runtime_dir, utf8_worker_child, source_name
):
    source = tmp_path / source_name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.touch()
    children = []
    requests = []

    def popen(command, **kwargs):
        requests.append(json.loads(Path(command[2]).read_text(encoding="utf-8")))
        child_command, environment = utf8_worker_child(command[1:])
        child = subprocess.Popen(child_command, env=environment, **kwargs)
        children.append(child)
        return child

    engine = LocalWhisperEngine(runtime_dir, popen=popen, timeout_seconds=20)
    manager = JobManager(str(tmp_path / "state" / "jobs.json"))
    job = manager.create_job(str(source.parent), [source.stem])

    TranscriptionRunner(manager, lambda _job: engine).run(job.job_id, CancellationToken())

    finished = manager.get_job(job.job_id)
    assert finished.status == FileStatus.DONE
    assert finished.files == {source.stem: FileStatus.DONE}
    assert finished.done_files == 1 and finished.failed_files == 0
    assert finished.error is None
    assert finished.batch_completed is True
    assert len(children) == 1 and children[0].poll() == 0
    assert not Path(requests[0]["output_dir"]).exists()
    paths = BundlePaths(**{key: source.with_suffix(f".{key}") for key in ("txt", "json", "srt")})
    OutputBundleValidator().validate(paths)
    assert paths.txt.read_text(encoding="utf-8") == "안녕하세요"
    assert json.loads(paths.json.read_text(encoding="utf-8"))["text"] == "안녕하세요"
    assert "안녕하세요" in paths.srt.read_text(encoding="utf-8")


@pytest.fixture
def canonical_result():
    return TranscriptionResult.from_engine_payload(
        {
            "text": "첫 문장 둘째 문장",
            "segments": [
                {"start": 0, "end": 1.234, "text": "첫 문장"},
                {"start": 61.005, "end": 62, "text": "둘째 문장"},
            ],
        }
    )


def test_txt_json_srt_write_and_validation(tmp_path, canonical_result):
    source = tmp_path / "강의.mp3"
    source.touch()
    paths = OutputBundleWriter().commit(source, canonical_result)
    assert paths.txt.read_text(encoding="utf-8") == "첫 문장 둘째 문장"
    payload = json.loads(paths.json.read_text(encoding="utf-8"))
    assert payload["text"] == canonical_result.text
    assert len(payload["segments"]) == 2
    srt = paths.srt.read_text(encoding="utf-8")
    assert "00:00:00,000 --> 00:00:01,234" in srt
    assert "00:01:01,005 --> 00:01:02,000" in srt


def test_empty_srt_allowed(tmp_path):
    source = tmp_path / "silence.mp3"
    source.touch()
    paths = OutputBundleWriter().commit(source, TranscriptionResult(text="무음", segments=[]))
    assert paths.srt.exists()
    assert paths.srt.stat().st_size == 0


@pytest.mark.parametrize(
    "mutate,code",
    [
        (lambda paths: paths.txt.write_text("", encoding="utf-8"), "TXT_INVALID"),
        (lambda paths: paths.json.write_text("not-json", encoding="utf-8"), "JSON_INVALID"),
        (lambda paths: paths.json.write_text('{"text": "x"}', encoding="utf-8"), "JSON_SCHEMA_INVALID"),
        (lambda paths: paths.srt.unlink(), "SRT_MISSING"),
    ],
)
def test_output_validation_failures(tmp_path, canonical_result, mutate, code):
    source = tmp_path / "invalid.mp3"
    source.touch()
    paths = OutputBundleWriter().commit(source, canonical_result)
    mutate(paths)
    with pytest.raises(EngineError) as caught:
        OutputBundleValidator().validate(paths)
    assert caught.value.code == code


def _old_bundle(source):
    paths = BundlePaths.final_for(source)
    paths.txt.write_text("old text", encoding="utf-8")
    paths.json.write_text('{"text":"old text","segments":[]}', encoding="utf-8")
    paths.srt.write_text("", encoding="utf-8")
    return paths


def test_invalid_new_result_preserves_existing_bundle(tmp_path):
    source = tmp_path / "lecture.mp3"
    source.touch()
    old = _old_bundle(source)
    with pytest.raises(EngineError):
        OutputBundleWriter().commit(source, TranscriptionResult(text="", segments=[]))
    assert old.txt.read_text(encoding="utf-8") == "old text"
    assert json.loads(old.json.read_text(encoding="utf-8"))["text"] == "old text"


def test_invalid_new_json_preserves_existing_bundle(tmp_path, canonical_result):
    source = tmp_path / "lecture.mp3"
    source.touch()
    old = _old_bundle(source)

    class CorruptJsonWriter(OutputBundleWriter):
        def _write_staged(self, paths, result):
            super()._write_staged(paths, result)
            paths.json.write_text("not-json", encoding="utf-8")

    with pytest.raises(EngineError):
        CorruptJsonWriter().commit(source, canonical_result)
    OutputBundleValidator().validate(old)


def test_invalid_segment_is_rejected():
    with pytest.raises(ValueError):
        TranscriptionResult.from_engine_payload(
            {"text": "bad", "segments": [{"start": 2, "end": 1, "text": "bad"}]}
        )


def test_valid_new_result_replaces_existing_bundle(tmp_path, canonical_result):
    source = tmp_path / "lecture.mp3"
    source.touch()
    old = _old_bundle(source)
    OutputBundleWriter().commit(source, canonical_result)
    assert old.txt.read_text(encoding="utf-8") == canonical_result.text


def test_replace_failure_rolls_back_existing_bundle(tmp_path, canonical_result):
    source = tmp_path / "lecture.mp3"
    source.touch()
    old = _old_bundle(source)

    def failing_replace(src: Path, dst: Path):
        if src.name.endswith(".json.tmp"):
            raise OSError("injected replace failure")
        src.replace(dst)

    with pytest.raises(EngineError):
        OutputBundleWriter(replace=failing_replace).commit(source, canonical_result)
    OutputBundleValidator().validate(old)
    assert old.txt.read_text(encoding="utf-8") == "old text"
