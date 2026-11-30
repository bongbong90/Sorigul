"""Official Colab upkeep (#60): token renew, owned Runtime / lock recovery,
stage progress and user guidance. No network, no Runtime create."""

import json
from types import SimpleNamespace

import pytest

from src.engines.official_colab import OfficialColabJobEngine
from src.services.colab_full_file_pipeline import PipelineCleanup, PipelineError, PipelineReport
from src.services.colab_maintenance import ColabMaintenance, recover_owned_runtimes, settle_file_checkpoints
from src.services.colab_runtime_ownership import OwnershipState, OwnershipStore
from src.services.official_colab_launcher import (
    FailClosedLaunchAuthorizer, OfficialColabLauncher, OwnedRuntimeProvisioningAuthorizer)


class Store:
    def __init__(self, *states):
        self.records = [SimpleNamespace(state=s, execution_id=f"{i:032x}") for i, s in enumerate(states)]

    def load(self):
        return list(self.records)


def checkpoint(root, name, status):
    path = root / ".pipeline-locks" / name / "attempt.json"
    path.parent.parent.mkdir(parents=True, exist_ok=True)
    with OwnershipStore(path.parent).transaction():  # as the pipeline creates it
        pass
    path.write_text(json.dumps(dict(version=1, execution_id="a" * 32, status=status)), encoding="utf-8")
    return path


@pytest.mark.parametrize("status,after", [("CLEANUP_REQUIRED", "FAILED"), ("STATE_UNCERTAIN", "FAILED"),
                                          ("ACTIVE", "FAILED"), ("COMPLETED", "COMPLETED")])
def test_checkpoints_settle_only_when_every_owned_runtime_is_cleaned(tmp_path, status, after):
    path = checkpoint(tmp_path, "f" * 64, status)
    cache_file = path.parent.parent.parent / "kept-cache.json"
    cache_file.write_text("verified chunks", encoding="utf-8")
    settle_file_checkpoints(tmp_path, Store(OwnershipState.CLEANED), job_active=lambda: False)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == after
    assert cache_file.read_text(encoding="utf-8") == "verified chunks"


@pytest.mark.parametrize("store,active", [(Store(OwnershipState.CLEANUP_REQUIRED), False),
                                          (Store(OwnershipState.CLEANED), True)])
def test_checkpoints_untouched_while_runtime_unresolved_or_job_active(tmp_path, store, active):
    path = checkpoint(tmp_path, "e" * 64, "CLEANUP_REQUIRED")
    assert settle_file_checkpoints(tmp_path, store, job_active=lambda: active) == 0
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "CLEANUP_REQUIRED"


def test_recovery_without_pending_records_needs_no_account_or_network():
    class Auth:
        def for_launch(self):
            raise AssertionError("no credential use when nothing is pending")
    assert recover_owned_runtimes(Auth(), Store(OwnershipState.CLEANED)) is True


def test_recovery_without_account_keeps_records_and_never_raises():
    class Auth:
        def for_launch(self):
            raise RuntimeError("offline")
    store = Store(OwnershipState.CLEANUP_REQUIRED)
    assert recover_owned_runtimes(Auth(), store) is False
    assert store.records[0].state is OwnershipState.CLEANUP_REQUIRED


def test_maintenance_renews_colab_and_drive_tokens_best_effort(tmp_path):
    calls = []
    colab = SimpleNamespace(refreshable=lambda: True,
                            check=lambda include_preflight: calls.append(("colab", include_preflight)))
    token = tmp_path / "drive.json"
    token.write_text("{}", encoding="utf-8")
    def drive_fail():
        calls.append("drive")
        raise RuntimeError("offline")
    drive = SimpleNamespace(token_path=token, ensure_client=drive_fail)
    ColabMaintenance(colab_auth=colab, drive_auth=drive, store=Store(), cache_root=tmp_path,
                     job_active=lambda: False).run_once()
    assert calls == [("colab", False), "drive"]


def test_expired_but_refreshable_account_is_not_reported_disconnected(tmp_path):
    class Credentials:
        def __call__(self):
            return None  # access token expired

        def refreshable(self):
            return True
    launcher = OfficialColabLauncher(credential_provider=Credentials(), ownership_store=Store(),
                                     authorizer=FailClosedLaunchAuthorizer(), cache_root=tmp_path)
    codes = [r["code"] for r in launcher.status()["reasons"]]
    assert "ACCOUNT_NOT_CONNECTED" not in codes
    assert codes == ["COST_GATE_CONDITIONAL"]


def test_product_provisioning_only_on_this_apps_runtime():
    authorizer = OwnedRuntimeProvisioningAuthorizer()
    assert authorizer.authorize(SimpleNamespace(name="runtimes/sorigul-" + "a" * 32))
    assert not authorizer.authorize(SimpleNamespace(name="runtimes/other"))
    assert not authorizer.authorize(None)


def report(diagnostic=None, signals=()):
    return PipelineReport("FAILED", "X", tuple(signals), (), False, PipelineCleanup(), diagnostic)


@pytest.mark.parametrize("stage,code,expected", [
    ("audio_decode", "KERNEL_EXECUTION_FAILED", "AUDIO_DECODE_FAILED"),
    ("model_init", "MODEL_LOAD_FAILED", "MODEL_LOAD_FAILED"),
    ("inference", "CUDA_FAILED", "DEVICE_FAILED"),
    (None, "PRIOR_EXECUTION_UNRESOLVED", "PRIOR_EXECUTION_UNRESOLVED")])
def test_user_guidance_follows_failure_stage(stage, code, expected):
    diagnostic = {"stage": stage, "exception": None, "message": None, "runtime": None} if stage else None
    error = OfficialColabJobEngine._normalize(PipelineError(code), report(diagnostic))
    assert error.code.endswith(expected) and error.user_message


def test_stage_progress_is_monotonic_and_never_reaches_100():
    seen = []

    class Pipeline:
        last_report = None

        def transcribe(self, source, token, event, progress):
            progress(0.0)
            for state, message in (("CHECKING", "GPU와 전사 환경을 확인하고 있습니다."),
                                   ("DOWNLOADING", "모델을 준비하고 있습니다."),
                                   ("READY", "전사 환경 준비가 완료되었습니다.")):
                event("info", "ColabProvisioning:" + state, message)
            progress(0.5)
            progress(1.0)
            raise PipelineError("X")

    engine = OfficialColabJobEngine(None, None, pipeline_factory=lambda *_: Pipeline())
    token = SimpleNamespace(raise_if_requested=lambda: None)
    with pytest.raises(Exception):
        engine.transcribe("x.mp3", token, lambda *a: None, seen.append)
    numbers = [v for v in seen if v is not None]
    assert numbers == sorted(numbers) and numbers[-1] < 1
    assert 0.02 in numbers and 0.2 in numbers and 0.575 in numbers and seen[-1] is None


# Product launch conditions (#60) -------------------------------------------

from src.services import colab_launch_preflight as preflight_module
from src.services.official_colab_launcher import LaunchCostConfirmation, ProductLaunchAuthorizer


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def preflight(binding="b" * 64, tier="FREE"):
    return SimpleNamespace(account_binding=binding, tier=SimpleNamespace(value=tier))


def test_cost_confirmation_is_user_evidence_single_use_and_short_lived():
    clock = Clock()
    confirmation = LaunchCostConfirmation(clock)
    assert confirmation.evidence() == {"cu_balance": "NOT_API_VERIFIABLE", "cost_confirmation": "MISSING"}
    confirmation.confirm("b" * 64, "FREE")
    assert confirmation.evidence()["cost_confirmation"] == "USER_CONFIRMED"
    assert confirmation.consume("b" * 64, "FREE") is True
    assert confirmation.consume("b" * 64, "FREE") is False  # one launch only
    confirmation.confirm("b" * 64, "FREE")
    clock.now += LaunchCostConfirmation.TTL_SECONDS + 1
    assert confirmation.consume("b" * 64, "FREE") is False  # not a standing guarantee


@pytest.mark.parametrize("binding,tier", [("c" * 64, "FREE"), ("b" * 64, "PAID")])
def test_account_or_subscription_change_voids_confirmation(binding, tier):
    confirmation = LaunchCostConfirmation(Clock())
    confirmation.confirm("b" * 64, "FREE")
    assert confirmation.consume(binding, tier) is False
    assert confirmation.evidence()["cost_confirmation"] == "MISSING"


def test_confirmation_only_for_a_verified_free_account():
    with pytest.raises(ValueError):
        LaunchCostConfirmation(Clock()).confirm("b" * 64, "PAID")


def test_user_consent_never_satisfies_the_policy_gate(monkeypatch):
    monkeypatch.setattr(preflight_module, "_VERIFIED_POLICY_GATES", frozenset())
    confirmation = LaunchCostConfirmation(Clock())
    confirmation.confirm("b" * 64, "FREE")
    authorizer = ProductLaunchAuthorizer(confirmation)
    assert authorizer.static_blockers() == ["POLICY_GATE_UNRESOLVED"]
    assert authorizer.authorize(preflight()) is False


def test_policy_verified_still_needs_fresh_matching_cost_confirmation(monkeypatch):
    monkeypatch.setattr(preflight_module, "_VERIFIED_POLICY_GATES", {preflight_module.POLICY_GATE})
    confirmation = LaunchCostConfirmation(Clock())
    authorizer = ProductLaunchAuthorizer(confirmation)
    assert authorizer.static_blockers() == ["COST_USER_CONFIRMATION_REQUIRED"]
    assert authorizer.authorize(preflight()) is False
    confirmation.confirm("b" * 64, "FREE")
    assert authorizer.static_blockers() == []
    assert authorizer.authorize(preflight()) is True
    assert authorizer.authorize(preflight()) is False

def test_job_and_rotating_log_only_store_failure_facts(tmp_path, monkeypatch):
    import json
    from src.engines import official_colab
    monkeypatch.setattr(official_colab, "get_app_data_dir", lambda: tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "core.log").write_bytes(b"." * (1024 * 1024))
    diagnostic = {"stage": "download_validation", "chunk": 5, "condition": "timestamp_reversed",
                  "line": 123, "location": "colab_full_file_pipeline.py:456",
                  "message": "secret private transcript", "runtime": {"token": "private"}}
    events = []
    official_colab._record_failure(report(diagnostic), PipelineError("RESULT_INVALID"),
                                   lambda *args: events.append(args))
    message = (logs / "core.log").read_text().strip()
    assert (logs / "core.log.1").is_file()
    assert events == [("error", "ColabDiagnostic", message)]
    # cleanup_required: the run's own remote cleanup verdict (#302/#303)
    assert json.loads(message) == {**{k: v for k, v in dict(diagnostic, code="X").items()
                                      if k not in ("message", "runtime")}, "cleanup_required": False}
