"""#302/#303: a transient communication failure on a read or before any remote
command is checked again within strict bounds; a rejection, an account
mismatch or an uncertain remote state never is. Diagnostics name the step."""

import functools
import json
import socket
import urllib.error
from email.message import Message

import httpx
import pytest

from src.domain.models import FileStatus
from src.domain.transcription import CancellationToken
from src.services.colab_account_verifier import GOOGLE_USERINFO_ENDPOINT, GoogleAccountVerifier
from src.services.colab_full_file_pipeline import ColabFullFilePipeline, PipelineError, checkpoint_path
from src.services.colab_jupyter_inference import ColabJupyterInference
from src.services.colab_runtime_client import ColabRuntimeClient, RuntimeClientError, RuntimeErrorCode
from src.services.colab_runtime_ownership import OwnershipState, OwnershipStore, RuntimeOwnership
import test_official_colab_desktop_launch as desktop
from test_colab_full_file_pipeline import collect, setup, ml  # noqa: F401
from test_colab_model_provisioner import Approve, actions, remote  # noqa: F401
from test_colab_runtime_client import OAUTH
from test_official_colab_desktop_launch import (  # noqa: F401
    create, deletes, env, posts, records, run as job_run,
)

BINDING = "a" * 64


# 1. UserInfo failure kinds ----------------------------------------------------

class Opener:
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    def open(self, request, timeout):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else (200, {"sub": "account-a"})
        if isinstance(outcome, BaseException):
            raise outcome
        status, body = outcome

        class Response:
            headers = Message()
            headers["Content-Type"] = "application/json"

            def __init__(self):
                self.status = status

            def geturl(self):
                return GOOGLE_USERINFO_ENDPOINT

            def read(self, limit):
                return body if isinstance(body, bytes) else json.dumps(body).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass
        return Response()


def http_error(status):
    return urllib.error.HTTPError(GOOGLE_USERINFO_ENDPOINT, status, "x", Message(), None)


@pytest.mark.parametrize("outcome,failure,status", [
    (socket.timeout("t"), "TIMEOUT", None),
    (urllib.error.URLError(TimeoutError()), "TIMEOUT", None),
    (urllib.error.URLError(ConnectionRefusedError()), "CONNECTION", None),
    (OSError("reset"), "CONNECTION", None),
    (http_error(503), "HTTP_STATUS", 503),
    (http_error(429), "HTTP_STATUS", 429),
    (http_error(401), "REJECTED", 401),
    (http_error(403), "REJECTED", 403),
    ((200, b"{not json"), "INVALID_RESPONSE", 200),
    ((200, {"error": "invalid_token"}), "REJECTED", 200),
    ((200, {"iss": "https://evil.example", "sub": "x"}), "REJECTED", 200),
])
def test_userinfo_failure_kinds_and_call_contract(outcome, failure, status):
    verifier = GoogleAccountVerifier(opener=Opener(outcome))
    assert verifier.verify(OAUTH) == (None, failure, status)
    assert GoogleAccountVerifier(opener=Opener(outcome))(OAUTH) is None  # unchanged contract
    binding, ok, code = GoogleAccountVerifier(opener=Opener()).verify(OAUTH)
    assert ok is None and code == 200 and binding == GoogleAccountVerifier(opener=Opener())(OAUTH)


# 2. Bounded account re-check in the runtime client ------------------------------

class Verifier:
    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    def verify(self, token):
        self.calls += 1
        return self.results.pop(0) if self.results else (BINDING, None, 200)

    def __call__(self, token):
        return self.verify(token)[0]


def client(verifier, slept, delays=(1.0, 2.0)):
    return ColabRuntimeClient(OAUTH, transport=httpx.MockTransport(lambda r: httpx.Response(500)),
                              account_verifier=verifier, sleep=slept.append, read_retry_delays=delays)


def test_transient_account_check_failure_is_rechecked_then_passes():
    slept, verifier = [], Verifier((None, "TIMEOUT", None), (None, "HTTP_STATUS", 503))
    assert client(verifier, slept).verified_account_binding() == BINDING
    assert verifier.calls == 3 and slept == [1.0, 2.0]


@pytest.mark.parametrize("failure,code", [("TIMEOUT", RuntimeErrorCode.NETWORK_TIMEOUT),
                                          ("CONNECTION", RuntimeErrorCode.NETWORK_ERROR),
                                          ("HTTP_STATUS", RuntimeErrorCode.NETWORK_ERROR)])
def test_retry_limit_ends_as_network_error_with_facts(failure, code):
    slept = []
    verifier = Verifier(*[(None, failure, 503 if failure == "HTTP_STATUS" else None)] * 3)
    with pytest.raises(RuntimeClientError) as exc:
        client(verifier, slept).verified_account_binding()
    assert exc.value.code is code and verifier.calls == 3 and slept == [1.0, 2.0]
    facts = exc.value.facts
    assert {k: facts[k] for k in ("step", "failure", "retries")} == {
        "step": "account_check", "failure": failure, "retries": 2}
    assert facts["http_status"] == (503 if failure == "HTTP_STATUS" else 0)


@pytest.mark.parametrize("result", [(None, "REJECTED", 401), (None, "REJECTED", 403),
                                    (None, "INVALID_RESPONSE", 200)])
def test_rejection_is_never_rechecked(result):
    slept, verifier = [], Verifier(result)
    with pytest.raises(RuntimeClientError) as exc:
        client(verifier, slept).verified_account_binding()
    assert exc.value.code is RuntimeErrorCode.PRECONDITION_UNVERIFIED
    assert verifier.calls == 1 and slept == [] and exc.value.facts["retries"] == 0


def test_user_stop_ends_rechecks_and_default_client_never_rechecks():
    slept, verifier = [], Verifier(*[(None, "TIMEOUT", None)] * 3)
    stopping = client(verifier, slept)
    stopping.set_retry_abort(lambda: True)
    with pytest.raises(RuntimeClientError):
        stopping.verified_account_binding()
    assert verifier.calls == 1 and slept == []
    verifier = Verifier(*[(None, "TIMEOUT", None)] * 3)
    with pytest.raises(RuntimeClientError) as exc:
        client(verifier, slept, delays=()).verified_account_binding()
    assert verifier.calls == 1 and exc.value.code is RuntimeErrorCode.NETWORK_TIMEOUT


@pytest.mark.parametrize("delays", [(1.0, 2.0, 3.0), (-1.0,), (float("inf"),), (True,)])
def test_retry_bounds_are_enforced(delays):
    with pytest.raises(ValueError):
        client(Verifier(), [], delays=delays)


# 3. Job level: #303 on a chunk upload ------------------------------------------

@pytest.fixture
def retrying(monkeypatch):
    """The product clients opt in to the bounded re-checks; the test clock never sleeps."""
    monkeypatch.setattr(desktop, "ColabRuntimeClient",
                        functools.partial(ColabRuntimeClient, read_retry_delays=(0.5, 1.0)))


def fail_userinfo_after_first_decode(env, *outcomes):
    """The next UserInfo calls after chunk 0 was decoded (the chunk 1 upload
    re-check) get these outcomes."""
    pending, original = list(outcomes), env.userinfo.open

    def open(request, timeout):
        if env.ml.decodes and pending:
            env.userinfo.calls += 1
            outcome = pending.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            env.userinfo.subject = outcome
        return original(request, timeout)
    env.userinfo.open = open
    return pending


def diagnostics(job):
    return [json.loads(e.message) for e in job.events if e.category == "ColabDiagnostic"]


def test_303_transient_account_check_recovers_and_job_completes(env, retrying):
    env.install()
    left = fail_userinfo_after_first_decode(env, socket.timeout("t"), http_error(503))
    finished = job_run(env, create(env))
    assert finished.status is FileStatus.DONE and not left
    assert len(posts(env)) == 1 and len(deletes(env)) == 1 and len(env.ml.decodes) == 2
    assert [r.state for r in records(env)] == [OwnershipState.CLEANED]
    assert diagnostics(finished) == []


def test_303_retry_limit_stops_as_network_error_keeps_cache_and_resumes(env, retrying):
    env.install()
    fail_userinfo_after_first_decode(env, *[socket.timeout("t")] * 3)
    finished = job_run(env, create(env))
    assert finished.status is FileStatus.FAILED and "전사 연결을 확인해 주세요." in finished.error
    assert "계정과 접근 권한" not in finished.error
    facts, = diagnostics(finished)
    assert {k: facts[k] for k in ("stage", "chunk", "step", "failure", "retries", "cleanup_required")} == {
        "stage": "upload", "chunk": 1, "step": "account_check", "failure": "TIMEOUT", "retries": 2,
        "cleanup_required": False}
    # The Runtime was deleted with the (recovered) account check: nothing blocks the next run.
    assert [r.state for r in records(env)] == [OwnershipState.CLEANED] and len(deletes(env)) == 1
    pipeline = env.pipelines[-1]
    assert pipeline.last_report.completed_indices == (0,)
    assert "REMOTE_STATE_UNCERTAIN" not in pipeline.last_report.signals
    attempt = checkpoint_path(env.root / "official-cache", env.source.resolve())
    assert json.loads(attempt.read_text(encoding="utf-8"))["status"] == "FAILED"
    decoded = len(env.ml.decodes)
    again = job_run(env, create(env))
    assert again.status is FileStatus.DONE and len(env.ml.decodes) == decoded + 1  # only chunk 1


def test_303_rejected_account_check_is_auth_and_not_rechecked(env, retrying):
    env.install()
    left = fail_userinfo_after_first_decode(env, http_error(401))
    finished = job_run(env, create(env))
    assert finished.status is FileStatus.FAILED and "계정과 접근 권한을 확인해 주세요." in finished.error
    facts, = diagnostics(finished)
    assert facts["step"] == "account_check" and facts["failure"] == "REJECTED" and facts["retries"] == 0
    assert not left and len(env.ml.decodes) == 1


def test_303_account_mismatch_is_never_retried_or_relabelled(env, retrying):
    env.install()
    fail_userinfo_after_first_decode(env, "other-account")
    finished = job_run(env, create(env))
    assert finished.status is FileStatus.FAILED and "계정과 접근 권한을 확인해 주세요." in finished.error
    assert len(env.ml.decodes) == 1 and len(posts(env)) == 1
    # The Runtime belongs to the first account: it is not deleted with another
    # account's token, and the next launch stays blocked until it is resolved.
    assert any(r.state is not OwnershipState.CLEANED for r in records(env))
    assert "OWNERSHIP_UNRESOLVED" in [r["code"] for r in env.routes.official_colab_status()["reasons"]]


def test_runtime_get_transient_failure_is_rechecked(env, retrying):
    env.install()
    original, state = env.runtime.handle, {"failed": 0}

    def handle(request):
        if (request.method == "GET" and "/runtimes/" in request.url.path and env.ml.decodes
                and state["failed"] < 2):
            state["failed"] += 1
            env.runtime.calls.append(request)
            return httpx.Response(503, json={"error": {"code": 503}})
        return original(request)
    env.runtime.handle = handle
    finished = job_run(env, create(env))
    assert state["failed"] == 2 and finished.status is FileStatus.DONE and len(posts(env)) == 1


def test_status_reports_active_owned_record_as_unresolved(env):
    # #303 observation: an ACTIVE_OWNED record is shown as a launch blocker.
    env.install()
    client = ColabRuntimeClient(OAUTH, transport=httpx.MockTransport(env.runtime.handle),
                                account_verifier=GoogleAccountVerifier(opener=env.userinfo))
    stale = RuntimeOwnership(env.store, client)
    stale.create()
    stale.close()
    client.close()
    assert [r.state for r in records(env)] == [OwnershipState.ACTIVE_OWNED]
    assert "OWNERSHIP_UNRESOLVED" in [r["code"] for r in env.routes.official_colab_status()["reasons"]]


# 4. #302: WebSocket before any command -----------------------------------------

@pytest.fixture
def fast_ws(monkeypatch):
    monkeypatch.setattr(ColabJupyterInference, "WS_RETRY_DELAYS", (0.0, 0.0))


class WsFailure(Exception):
    def __init__(self, status=None):
        super().__init__("SECRET_TOKEN handshake")
        self.response = type("R", (), {"status_code": status})() if status else None


def flaky_ws(setup, failures):
    original, state = setup.server.connect, {"calls": 0}

    def connect(url, headers, timeout):
        state["calls"] += 1
        if failures:
            raise failures.pop(0)
        return original(url, headers, timeout)
    setup.server.connect = connect
    return state


def provisioning(setup):
    pipeline = setup.pipeline()
    pipeline._provisioning_authorizer = Approve()
    return pipeline


def attempt_status(setup):
    return json.loads(checkpoint_path(setup.cache.root, setup.source.resolve()).read_text(encoding="utf-8"))["status"]


def test_302_ws_handshake_failure_is_reconnected_before_check(setup, remote, fast_ws):
    state = flaky_ws(setup, [TimeoutError(), WsFailure(503)])
    result, error, _ = collect(setup, provisioning(setup))
    assert error is None and result.text == "한국어 조각 0\n한국어 조각 1"
    assert state["calls"] == 3 and actions(setup.server)[0] == "CHECK"
    assert len([c for c in setup.server.calls if c == ("POST", "/api/kernels")]) == 1


def test_302_ws_retry_limit_is_connection_failure_not_uncertain(setup, remote, fast_ws):
    state = flaky_ws(setup, [TimeoutError()] * 3)
    pipeline = provisioning(setup)
    _, error, events = collect(setup, pipeline)
    assert error.code == "CONNECTION_FAILED" and state["calls"] == 3
    report = pipeline.last_report
    assert "REMOTE_STATE_UNCERTAIN" not in report.signals and "NETWORK_ERROR" in report.signals
    facts = report.diagnostic
    assert {k: facts[k] for k in ("stage", "step", "action", "failure", "retries", "sent", "reply", "idle")} == {
        "stage": "preparation", "step": "ws_connect", "action": "CHECK", "failure": "TIMEOUT",
        "retries": 2, "sent": False, "reply": False, "idle": False}
    assert actions(setup.server) == [] and not report.cleanup.cleanup_required
    assert ("DELETE", "/api/kernels/owned-kernel") in setup.server.calls  # the owned kernel is removed
    assert attempt_status(setup) == "FAILED"  # a retry is not blocked
    result, error, _ = collect(setup, provisioning(setup))  # the next run needs no restart
    assert error is None and result.text


def ws_closed_during_handshake():
    from websockets.exceptions import InvalidMessage
    return InvalidMessage("did not receive a valid HTTP response")


@pytest.mark.parametrize("failure", [ConnectionResetError(), WsFailure(429), WsFailure(502),
                                     "handshake_cut"])
def test_302_only_transient_ws_failures_are_reconnected(setup, remote, fast_ws, failure):
    failure = ws_closed_during_handshake() if failure == "handshake_cut" else failure
    state = flaky_ws(setup, [failure])
    result, error, _ = collect(setup, provisioning(setup))
    assert error is None and result.text and state["calls"] == 2


@pytest.mark.parametrize("failure,kind,status", [
    (WsFailure(404), "HTTP_STATUS", 404), (WsFailure(400), "HTTP_STATUS", 400),
    (ValueError("bad uri"), "INVALID_RESPONSE", 0),
    (__import__("ssl").SSLCertVerificationError("certificate verify failed"), "REJECTED", 0)])
def test_302_final_ws_failures_are_not_reconnected(setup, remote, fast_ws, failure, kind, status):
    state = flaky_ws(setup, [failure])
    pipeline = provisioning(setup)
    _, error, _ = collect(setup, pipeline)
    assert state["calls"] == 1 and error.code == "CONNECTION_FAILED"
    facts = pipeline.last_report.diagnostic
    assert (facts["step"], facts["failure"], facts["http_status"], facts["retries"]) == ("ws_connect", kind, status, 0)
    assert "REMOTE_STATE_UNCERTAIN" not in pipeline.last_report.signals and actions(setup.server) == []


def test_302_later_failure_after_reconnect_records_its_own_cause(setup, remote, fast_ws):
    # A handshake timeout is followed by a successful reconnect; the CHECK reply
    # is then lost. The diagnostic must name the lost reply, not the old timeout.
    flaky_ws(setup, [TimeoutError()])
    original_recv = setup.server.ws.recv

    def recv(timeout):
        if actions(setup.server):
            raise ConnectionResetError("SECRET_TOKEN lost")
        return original_recv(timeout)
    setup.server.ws.recv = recv
    pipeline = provisioning(setup)
    _, error, _ = collect(setup, pipeline)
    assert error.code == "STATE_UNCERTAIN"
    facts = pipeline.last_report.diagnostic
    assert (facts["step"], facts["failure"], facts["http_status"]) == ("execute", "CONNECTION", 0)
    assert facts["sent"] is True and facts["reply"] is False and actions(setup.server) == ["CHECK"]


def test_302_ws_rejection_is_not_retried(setup, remote, fast_ws):
    state = flaky_ws(setup, [WsFailure(403)])
    pipeline = provisioning(setup)
    _, error, _ = collect(setup, pipeline)
    assert state["calls"] == 1 and "REMOTE_STATE_UNCERTAIN" not in pipeline.last_report.signals
    assert error.code == "AUTH_REJECTED" and "AUTH_ACCESS_REQUIRED" in pipeline.last_report.signals
    assert pipeline.last_report.diagnostic["http_status"] == 403


def test_302_lost_reply_after_check_was_sent_stays_uncertain(setup, remote, fast_ws):
    original_recv = setup.server.ws.recv

    def recv(timeout):
        if actions(setup.server):
            raise OSError("SECRET_TOKEN lost")
        return original_recv(timeout)
    setup.server.ws.recv = recv
    pipeline = provisioning(setup)
    _, error, _ = collect(setup, pipeline)
    assert error.code == "STATE_UNCERTAIN" and "REMOTE_STATE_UNCERTAIN" in pipeline.last_report.signals
    facts = pipeline.last_report.diagnostic
    assert facts["step"] == "execute" and facts["sent"] is True and facts["reply"] is False
    assert actions(setup.server) == ["CHECK"]  # never re-sent
    assert attempt_status(setup) == "STATE_UNCERTAIN"


def test_302_user_stop_during_ws_reconnect_ends_without_retry(setup, remote, monkeypatch):
    token, calls = CancellationToken(), []
    monkeypatch.setattr(ColabJupyterInference, "WS_RETRY_DELAYS", (0.0, 0.0))

    def failing(url, headers, timeout):
        calls.append(url)
        token.request_stop()
        raise TimeoutError()
    setup.server.connect = failing
    pipeline = provisioning(setup)
    from src.domain.transcription import StopRequested
    with pytest.raises(StopRequested):
        pipeline.transcribe(setup.source, token, lambda *a: None, lambda _: None)
    assert len(calls) == 1 and actions(setup.server) == []


# 5. #302: a settled launch instead of a restart ------------------------------

def write_attempt(env, status):
    path = checkpoint_path(env.root / "official-cache", env.source.resolve())
    with OwnershipStore(path.parent).transaction():  # created the way the pipeline does
        ColabFullFilePipeline._checkpoint(path, "e" * 32, status)
    return path


@pytest.mark.parametrize("status", ["STATE_UNCERTAIN", "ACTIVE", "CLEANUP_REQUIRED"])
def test_prior_failed_attempt_is_settled_at_launch_without_restart(env, status):
    env.install()
    path = write_attempt(env, status)
    finished = job_run(env, create(env))
    assert finished.status is FileStatus.DONE and len(posts(env)) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "COMPLETED"


def test_locked_or_unreadable_attempt_blocks_before_any_runtime(env):
    env.install()
    path = write_attempt(env, "STATE_UNCERTAIN")
    with OwnershipStore(path.parent).transaction():  # an attempt still holds the file lock
        finished = job_run(env, create(env))
    assert finished.status is FileStatus.FAILED and posts(env) == []
    assert env.launch_errors[-1] == "OFFICIAL_COLAB_PRIOR_EXECUTION_UNRESOLVED"
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "STATE_UNCERTAIN"
    path.write_text("{corrupt", encoding="utf-8")
    finished = job_run(env, create(env))
    assert finished.status is FileStatus.FAILED and posts(env) == []


def test_unresolved_runtime_keeps_attempt_unchanged(env):
    env.install()
    path = write_attempt(env, "STATE_UNCERTAIN")
    client = ColabRuntimeClient(OAUTH, transport=httpx.MockTransport(env.runtime.handle),
                                account_verifier=GoogleAccountVerifier(opener=env.userinfo))
    stale = RuntimeOwnership(env.store, client)
    stale.create()
    stale.close()
    client.close()
    posts_before = len(posts(env))
    finished = job_run(env, desktop.forged(env))
    assert finished.status is FileStatus.FAILED and len(posts(env)) == posts_before
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "STATE_UNCERTAIN"
