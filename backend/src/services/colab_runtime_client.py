"""Consumer Colab lifecycle only; no OAuth flow, Jupyter, Drive or Job wiring.

One instance represents one user-authorized attempt, bound to one Google account.
The caller supplies that account's access token; never reuse this instance for
another account. FREE/eligible are NOT proof of zero paid-CU consumption. There
is no invented freeOnly flag. Live use still needs a separate approval gate.

Contract checked 2026-11-13:
https://developers.google.com/colab/api/reference/rest/v1beta/runtimes
https://developers.google.com/colab/api/reference/rest/v1beta/runtimes/create
https://developers.google.com/colab/api/reference/rest/v1/operations/get
https://colaboratory.googleapis.com/$discovery/rest?version=v1beta
"""

import json
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Callable
from urllib.parse import urlsplit

import httpx


API_ROOT = "https://colaboratory.googleapis.com"
USAGE_URL = "https://colab.research.google.com/tun/m/ccu-info?authuser=0"
T4_STANDARD = {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}


class RuntimeErrorCode(str, Enum):
    FREE_GPU_UNAVAILABLE = "COLAB_FREE_GPU_UNAVAILABLE"
    USAGE_LIMIT = "COLAB_USAGE_LIMIT"
    ACCESS_DENIED = "COLAB_ACCESS_DENIED"
    AUTH_EXPIRED = "COLAB_AUTH_EXPIRED"
    CREATE_OPERATION_DEADLINE = "COLAB_CREATE_OPERATION_DEADLINE"
    CREATE_FAILED = "COLAB_RUNTIME_CREATE_FAILED"
    NETWORK_TIMEOUT = "COLAB_NETWORK_TIMEOUT"
    NETWORK_ERROR = "COLAB_NETWORK_ERROR"
    STATE_UNCERTAIN = "COLAB_RUNTIME_STATE_UNCERTAIN"
    DELETE_FAILED = "COLAB_RUNTIME_DELETE_FAILED"
    SERVICE_RESTRICTED = "COLAB_SERVICE_RESTRICTED"
    PRECONDITION_UNVERIFIED = "COLAB_PRECONDITION_UNVERIFIED"
    DUPLICATE_CREATE = "COLAB_DUPLICATE_CREATE_BLOCKED"
    NOT_OWNED = "COLAB_RUNTIME_NOT_OWNED"
    # The create Operation is still pending: Google is allocating the GPU.
    # Distinct from transcription errors; cleanup obligation is kept.
    CREATE_WAIT_EXCEEDED = "COLAB_GPU_ALLOCATION_WAIT_EXCEEDED"
    CREATE_WAIT_CANCELLED = "COLAB_GPU_ALLOCATION_WAIT_CANCELLED"


# UserInfo failure kinds that say nothing about the account (#303).
_TRANSIENT_VERIFY = frozenset({"TIMEOUT", "CONNECTION", "HTTP_STATUS"})
PRODUCT_READ_RETRY_DELAYS = (1.0, 2.0)  # at most two extra checks, ~3 s waiting


class RuntimeClientError(Exception):
    """Safe to log: no remote message, URL, token or arbitrary ErrorInfo text.

    A Job layer may consider Local only when local_fallback_allowed is true;
    it must resolve cleanup_required first. This module never changes engines.
    """

    def __init__(self, code: RuntimeErrorCode, *, cause_code=None, http_status=None,
                 cleanup_required=False, facts=None):
        super().__init__(code.value)
        self.code = code
        # Fixed-kind diagnostic facts only (step, failure kind, status, counts).
        self.facts = dict(facts or {})
        self.cause_code = cause_code
        self.http_status = http_status
        self.cleanup_required = cleanup_required
        self.needs_reauthentication = (cause_code or code) == RuntimeErrorCode.AUTH_EXPIRED
        self.local_fallback_allowed = not cleanup_required and code not in {
            RuntimeErrorCode.DUPLICATE_CREATE, RuntimeErrorCode.NOT_OWNED,
        }
        self.retryable = False


@dataclass(frozen=True)
class ConnectionInfo:
    url: str = field(repr=False)
    token: str = field(repr=False)
    expire_time: datetime


@dataclass(frozen=True)
class OwnedRuntime:
    name: str
    connection_info: ConnectionInfo = field(repr=False)


class ColabRuntimeClient:
    """At most one POST, even after failure/delete or concurrent duplicate calls.

    This low-level client doesn't persist itself. RuntimeOwnership supplies
    durable checkpoints and verified-account recovery. Keep this object until
    cleanup is confirmed. Only its generated runtimeId is managed;
    arbitrary runtime names and existing account runtimes cannot be deleted.
    If the POST response is lost before an operation name is received, cleanup
    remains unresolved; the caller must surface that state, not create again
    or claim deletion. Known pending operations can be explicitly resumed.
    """

    def __init__(self, access_token: str, *, transport=None, timeout_seconds=10.0,
                 max_polls=30, poll_interval_seconds=1.0,
                 sleep: Callable[[float], None] = time.sleep,
                 account_verifier: Callable[[str], str | None] | None = None,
                 create_wait_seconds=300.0, create_poll_interval_seconds=2.0,
                 clock: Callable[[], float] = time.monotonic,
                 read_retry_delays=()):
        if not isinstance(access_token, str) or not access_token.strip() or any(
            ord(char) < 33 or ord(char) > 126 for char in access_token
        ):
            raise RuntimeClientError(RuntimeErrorCode.AUTH_EXPIRED)
        if (not math.isfinite(timeout_seconds) or timeout_seconds <= 0
                or not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0
                or type(max_polls) is not int or not 1 <= max_polls <= 120
                or not math.isfinite(create_wait_seconds) or not 0 < create_wait_seconds <= 600
                or not math.isfinite(create_poll_interval_seconds) or create_poll_interval_seconds <= 0):
            raise ValueError("Invalid bounded request/poll configuration")
        read_retry_delays = tuple(read_retry_delays)
        if len(read_retry_delays) > 2 or any(
                isinstance(d, bool) or not isinstance(d, (int, float)) or not math.isfinite(d)
                or not 0 <= d <= 5 for d in read_retry_delays):
            raise ValueError("Invalid read retry delays")
        # Extra checks after a TRANSIENT failure of a read that changes nothing
        # remotely: the UserInfo account check and runtimes.get (#303). Off
        # unless the product factory opts in; a rejection is never retried.
        self._read_retry_delays = read_retry_delays
        self._retry_abort = None
        self._http = httpx.Client(
            headers={"Authorization": f"Bearer {access_token}"},
            transport=transport, timeout=timeout_seconds, follow_redirects=False,
            trust_env=False,
        )
        self._max_polls = max_polls
        self._interval = poll_interval_seconds
        self._sleep = sleep
        # Only the create path waits this long (GPU allocation); recovery keeps
        # the short bounded poll because it runs under the ownership lock.
        self._create_wait = create_wait_seconds
        self._create_interval = create_poll_interval_seconds
        self._clock = clock
        self._create_wait_observer = None
        self._create_abort_requested = None
        self._lock = threading.RLock()
        self._attempted = False
        self._runtime_name = None
        self._operation_name = None
        self._pending_operation = False
        self._cleanup_required = False
        self._request_id = str(uuid.uuid4())
        self._candidate_name = f"runtimes/sorigul-{uuid.uuid4().hex}"
        self._account_verifier = account_verifier
        self._account_binding = None
        self._checkpoint = None

    @property
    def cleanup_required(self):
        return self._cleanup_required

    @property
    def request_id(self):
        return self._request_id

    @property
    def candidate_runtime_name(self):
        return self._candidate_name

    @property
    def creation_available(self):
        with self._lock:
            return not self._attempted

    def verified_account_binding(self):
        """Trusted adapter must verify issuer/subject for THIS access token and
        return its SHA256 fingerprint (never email/token). No verifier is
        supplied by default; a user-entered account label is not verification.
        This method does not implement an OAuth flow or call Google itself.
        """
        started, retries = self._clock(), 0
        while True:
            binding, failure, status = self._verify_once()
            if failure is None:
                return binding
            if failure in _TRANSIENT_VERIFY and self._may_retry(retries):
                self._sleep(self._read_retry_delays[retries])
                retries += 1
                continue
            facts = {"step": "account_check", "failure": failure, "http_status": status or 0,
                     "retries": retries, "elapsed_ms": int((self._clock() - started) * 1000)}
            # A transient failure stays a network error: the account was not
            # rejected, but nothing remote may proceed without the check.
            code = (RuntimeErrorCode.NETWORK_TIMEOUT if failure == "TIMEOUT"
                    else RuntimeErrorCode.NETWORK_ERROR if failure in _TRANSIENT_VERIFY
                    else RuntimeErrorCode.PRECONDITION_UNVERIFIED)
            raise RuntimeClientError(code, http_status=status,
                                     cleanup_required=self._cleanup_required, facts=facts)

    def _verify_once(self):
        """(binding, failure kind, http status) for this client's token."""
        if self._account_verifier is None:
            return None, "REJECTED", None
        token = self._http.headers["Authorization"][7:]
        try:
            verify = getattr(self._account_verifier, "verify", None)
            if callable(verify):
                binding, failure, status = verify(token)
            else:  # plain callable: binding or None, no failure kind
                binding, failure, status = self._account_verifier(token), None, None
        except Exception:
            return None, "REJECTED", None
        if not isinstance(binding, str) or not re.fullmatch(r"[0-9a-f]{64}", binding):
            return None, failure or "REJECTED", status
        return binding, None, status

    def set_retry_abort(self, abort_requested):
        """A user stop/cancel check consulted before each extra read check."""
        self._retry_abort = abort_requested

    def _may_retry(self, retries):
        if retries >= len(self._read_retry_delays):
            return False
        try:
            return not (self._retry_abort is not None and self._retry_abort())
        except Exception:
            return False

    def _emit_checkpoint(self, phase):
        if self._checkpoint is not None:
            # Strictly identifiers/status only: never pass a raw API response.
            self._checkpoint(phase, self._operation_name)

    def close(self):
        """Close HTTP only. Never claim remote cleanup merely on local close."""
        self._http.close()

    @staticmethod
    def _classify(error, http_status=None):
        # Only structured, recognized codes are inspected. Never keep messages,
        # arbitrary reasons, metadata or error bodies on public exceptions.
        status = error.get("status")
        grpc = error.get("code")
        details = error.get("details", [])
        reasons = {
            item.get("reason") for item in details
            if isinstance(item, dict)
            and item.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo"
            and isinstance(item.get("reason"), str)
        } if isinstance(details, list) else set()
        if http_status == 401 or status == "UNAUTHENTICATED" or grpc == 16:
            return RuntimeErrorCode.AUTH_EXPIRED
        if reasons & {"POLICY_VIOLATION", "SERVICE_DISABLED", "ACCOUNT_RESTRICTED"}:
            return RuntimeErrorCode.SERVICE_RESTRICTED
        if reasons & {"GPU_UNAVAILABLE", "ACCELERATOR_UNAVAILABLE", "NO_AVAILABLE_RESOURCES"}:
            return RuntimeErrorCode.FREE_GPU_UNAVAILABLE
        if http_status == 429 or status == "RESOURCE_EXHAUSTED" or grpc == 8:
            return RuntimeErrorCode.USAGE_LIMIT
        if http_status == 403 or status == "PERMISSION_DENIED" or grpc == 7:
            return RuntimeErrorCode.ACCESS_DENIED
        if status == "FAILED_PRECONDITION" or grpc == 9:
            return RuntimeErrorCode.SERVICE_RESTRICTED
        if http_status is not None and 500 <= http_status <= 599:
            return RuntimeErrorCode.NETWORK_ERROR
        # Only a terminal create Operation has no HTTP error status here.
        if http_status is None and (grpc == 4 or status == "DEADLINE_EXCEEDED"
                                    or "DEADLINE_EXCEEDED" in reasons):
            return RuntimeErrorCode.CREATE_OPERATION_DEADLINE
        return RuntimeErrorCode.CREATE_FAILED

    def _request(self, method, path, *, body=None, params=None):
        # All call sites use constant API paths or validated operation/owned IDs.
        if self._account_binding is not None and self.verified_account_binding() != self._account_binding:
            raise RuntimeClientError(RuntimeErrorCode.NOT_OWNED,
                                     cleanup_required=self._cleanup_required)
        code = None
        payload = None
        status = None
        try:
            response = self._http.request(method, API_ROOT + path, json=body, params=params)
            status = response.status_code
            try:
                payload = response.json()
            except ValueError:
                pass
            if not 200 <= status < 300:
                error = payload.get("error", {}) if isinstance(payload, dict) else {}
                code = self._classify(error if isinstance(error, dict) else {}, status)
                if code == RuntimeErrorCode.CREATE_FAILED and method != "POST":
                    code = RuntimeErrorCode.STATE_UNCERTAIN
            elif not isinstance(payload, dict):
                code = RuntimeErrorCode.STATE_UNCERTAIN
        except httpx.TimeoutException:
            code = RuntimeErrorCode.NETWORK_TIMEOUT
        except httpx.HTTPError:
            code = RuntimeErrorCode.NETWORK_ERROR
        # Raise outside handlers, so raw httpx exceptions/headers are not chained.
        if code is not None:
            raise RuntimeClientError(code, http_status=status,
                                     cleanup_required=self._cleanup_required)
        return payload

    def get_account_usage(self):
        """Read the account snapshot used by google-colab-cli's usage command."""
        try:
            response = self._http.get(USAGE_URL, headers={
                "Accept": "application/json", "X-Colab-Client-Agent": "sorigul",
            })
            if response.status_code != 200:
                return None
            payload = json.loads(response.text.removeprefix(")]}'\n"))
            if not isinstance(payload, dict):
                return None
            balance = payload.get("currentBalance")
            rate = payload.get("consumptionRateHourly")
            count = payload.get("assignmentsCount")
            if any(type(n) not in (float, int) or not math.isfinite(n) or n < 0
                   for n in (balance, rate)):
                return None
            if type(count) is not int or count < 0:
                return None
            return {"balance": balance, "hourly_rate": rate, "assignments": count}
        except (httpx.HTTPError, ValueError, OverflowError):
            return None

    def count_active_runtimes(self):
        """Public runtimes.list read. The tunnel CU snapshot rejects non-CLI
        OAuth clients (401), so this is the only official assignment count."""
        try:
            payload = self._request("GET", "/v1beta/runtimes")
        except RuntimeClientError:
            return None
        runtimes = payload.get("runtimes", [])
        if not isinstance(runtimes, list) or payload.get("nextPageToken"):
            return None  # never under-report a partial page
        return len(runtimes)

    def get_subscription(self):
        payload = self._request("GET", "/v1beta/subscription")
        if payload.get("name") != "subscription" or payload.get("tier") != "SUBSCRIPTION_TIER_FREE":
            raise RuntimeClientError(RuntimeErrorCode.PRECONDITION_UNVERIFIED,
                                     cleanup_required=self._cleanup_required)
        return "SUBSCRIPTION_TIER_FREE"

    def list_runtime_specs(self):
        """Read specs without exposing arbitrary remote metadata in results."""
        payload = self._request("GET", "/v1beta/runtimespecs")
        specs = payload.get("runtimeSpecs")
        if not isinstance(specs, list) or any(not isinstance(item, dict) for item in specs):
            raise RuntimeClientError(RuntimeErrorCode.PRECONDITION_UNVERIFIED,
                                     cleanup_required=self._cleanup_required)
        # Return a copy of only the documented fields; never retain raw bodies.
        return [{"key": item.get("key"), "eligible": item.get("eligible", False)} for item in specs]

    def check_t4_eligibility(self):
        specs = self.list_runtime_specs()
        matches = [item for item in specs if item.get("key") == T4_STANDARD]
        if len(matches) != 1 or matches[0].get("eligible") is not True:
            raise RuntimeClientError(RuntimeErrorCode.FREE_GPU_UNAVAILABLE,
                                     cleanup_required=self._cleanup_required)
        return dict(T4_STANDARD)

    def set_create_wait_hooks(self, *, observer=None, abort_requested=None):
        """observer(elapsed_seconds) while Google allocates the GPU;
        abort_requested() -> True stops waiting (user stop/cancel). Neither
        ever sends a request; a stopped wait keeps the cleanup obligation."""
        self._create_wait_observer = observer
        self._create_abort_requested = abort_requested

    def create_runtime(self, *, checkpoint=None, account_binding=None):
        with self._lock:
            if self._attempted:
                raise RuntimeClientError(RuntimeErrorCode.DUPLICATE_CREATE,
                                         cleanup_required=self._cleanup_required)
            self._attempted = True
            if checkpoint is not None:
                if account_binding is None or self.verified_account_binding() != account_binding:
                    raise RuntimeClientError(RuntimeErrorCode.NOT_OWNED)
                self._account_binding, self._checkpoint = account_binding, checkpoint
            self.get_subscription()
            spec = self.check_t4_eligibility()
            self._emit_checkpoint("CREATE_STARTED")  # Durable before POST.
            # Own only our random, client-specified ID, never a name from a list.
            # Set before POST: a timeout may still have created this resource.
            self._runtime_name = self._candidate_name
            self._cleanup_required = True
            self._pending_operation = True
            try:
                operation = self._request(
                    "POST", "/v1beta/runtimes", body={"runtimeSpec": spec},
                    params={"requestId": self._request_id,
                            "runtimeId": self._runtime_name.split("/")[1]},
                )
            except RuntimeClientError as exc:
                if exc.http_status in {400, 401, 403, 404, 409, 429}:
                    # Definitive rejection, including collisions: do not delete
                    # an existing assignment that this attempt did not create.
                    self._pending_operation = False
                    self._cleanup_required = False
                    self._runtime_name = None
                    self._emit_checkpoint("CREATE_REJECTED")
                    raise RuntimeClientError(exc.code, http_status=exc.http_status) from None
                raise
            return self._finish_operation(operation, create_wait=True)

    def _create_wait_tick(self, started):
        """Between create-Operation GETs only. Returns the error to raise, or None."""
        elapsed = self._clock() - started
        abort = self._create_abort_requested
        try:
            aborted = abort is not None and abort() is True
        except Exception:
            aborted = False
        if aborted:
            return RuntimeClientError(RuntimeErrorCode.CREATE_WAIT_CANCELLED, cleanup_required=True)
        if elapsed >= self._create_wait:
            return RuntimeClientError(RuntimeErrorCode.CREATE_WAIT_EXCEEDED, cleanup_required=True)
        observer = self._create_wait_observer
        if observer is not None:
            try:
                observer(elapsed)
            except Exception:
                pass
        return None

    def _finish_operation(self, operation, *, create_wait=False):
        name = operation.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"operations/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", name):
            raise RuntimeClientError(RuntimeErrorCode.STATE_UNCERTAIN, cleanup_required=True)
        if self._operation_name is not None and name != self._operation_name:
            raise RuntimeClientError(RuntimeErrorCode.STATE_UNCERTAIN, cleanup_required=True)
        self._operation_name = name
        started = self._clock()
        poll = 0
        while True:
            self._emit_checkpoint("OPERATION_OBSERVED")
            done = operation.get("done", False)
            if type(done) is not bool or (not done and ("error" in operation or "response" in operation)):
                break
            if done:
                if "error" in operation and "response" not in operation and isinstance(operation["error"], dict):
                    self._pending_operation = False
                    if (operation["error"].get("code") == 6
                            or operation["error"].get("status") == "ALREADY_EXISTS"):
                        self._runtime_name = None
                        self._cleanup_required = False
                        self._emit_checkpoint("CREATE_REJECTED")
                        raise RuntimeClientError(RuntimeErrorCode.CREATE_FAILED,
                                                 cause_code=RuntimeErrorCode.NOT_OWNED)
                    # Failure can be ambiguous; keep cleanup obligation until a
                    # successful DELETE or a definitive not-found verification.
                    self._create_operation_failed = True
                    raise RuntimeClientError(self._classify(operation["error"]), cleanup_required=True)
                response = operation.get("response")
                if "error" in operation or not isinstance(response, dict) or response.get("name") != self._runtime_name:
                    break
                self._pending_operation = False
                return self.get_owned_runtime()
            if create_wait:
                stop = self._create_wait_tick(started)
                if stop is not None:
                    raise stop
                self._sleep(self._create_interval)
            else:
                if poll == self._max_polls:
                    break
                self._sleep(self._interval)
            poll += 1
            # Official Operation status lookup only; never a second create POST.
            operation = self._request("GET", "/v1/" + name)
            if operation.get("name") != name:
                break
        raise RuntimeClientError(RuntimeErrorCode.STATE_UNCERTAIN, cleanup_required=True)

    def resume_operation(self):
        """Explicit bounded reconciliation; never issues another create POST."""
        with self._lock:
            if not self._pending_operation or self._operation_name is None:
                raise RuntimeClientError(RuntimeErrorCode.STATE_UNCERTAIN,
                                         cleanup_required=self._cleanup_required)
            return self._finish_operation(self._request("GET", "/v1/" + self._operation_name))

    def get_owned_runtime(self):
        with self._lock:
            return self._get_owned_runtime()

    def _get_owned_runtime(self):
        if self._runtime_name is None:
            raise RuntimeClientError(RuntimeErrorCode.NOT_OWNED)
        started, retries = self._clock(), 0
        while True:
            try:
                payload = self._request("GET", "/v1beta/" + self._runtime_name)
                break
            except RuntimeClientError as exc:
                # runtimes.get is read-only: a timeout/5xx/connection failure may
                # be checked again. Account/auth/ownership results never are.
                transient = exc.code in (RuntimeErrorCode.NETWORK_TIMEOUT, RuntimeErrorCode.NETWORK_ERROR)
                if transient and exc.facts.get("step") != "account_check" and self._may_retry(retries):
                    self._sleep(self._read_retry_delays[retries])
                    retries += 1
                    continue
                if transient and not exc.facts:
                    exc.facts = {"step": "runtime_get", "http_status": exc.http_status or 0,
                                 "failure": "TIMEOUT" if exc.code is RuntimeErrorCode.NETWORK_TIMEOUT
                                 else "HTTP_STATUS" if exc.http_status else "CONNECTION",
                                 "retries": retries, "elapsed_ms": int((self._clock() - started) * 1000)}
                raise
        connection = payload.get("connectionInfo")
        try:
            if payload.get("name") != self._runtime_name or payload.get("runtimeSpec") != T4_STANDARD:
                raise ValueError
            if not isinstance(connection, dict):
                raise ValueError
            url, token = connection.get("url"), connection.get("token")
            if not isinstance(url, str) or not isinstance(token, str) or not token:
                raise ValueError
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                raise ValueError
            expiry = datetime.fromisoformat(connection["expireTime"].replace("Z", "+00:00"))
            if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError):
            raise RuntimeClientError(RuntimeErrorCode.STATE_UNCERTAIN, cleanup_required=True) from None
        self._emit_checkpoint("RUNTIME_CONFIRMED")
        return OwnedRuntime(self._runtime_name, ConnectionInfo(url, token, expiry))

    def recover_attempt(self, *, request_id, runtime_name, operation_name,
                        account_binding, checkpoint):
        """Reconcile ONE persisted attempt through its Operation, never POST.
        No operation evidence means no adoption. The coordinator validates
        durable records and must hold its storage lock for this whole call.
        """
        with self._lock:
            if self._attempted:
                raise RuntimeClientError(RuntimeErrorCode.DUPLICATE_CREATE)
            try:
                valid = (str(uuid.UUID(request_id, version=4)) == request_id
                         and uuid.UUID(request_id).version == 4
                         and re.fullmatch(r"runtimes/sorigul-[0-9a-f]{32}", runtime_name)
                         and re.fullmatch(r"operations/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", operation_name))
            except (ValueError, TypeError, AttributeError):
                valid = False
            if not valid or self.verified_account_binding() != account_binding:
                raise RuntimeClientError(RuntimeErrorCode.NOT_OWNED, cleanup_required=True)
            self._attempted = True
            self._request_id, self._candidate_name = request_id, runtime_name
            self._runtime_name, self._operation_name = runtime_name, operation_name
            self._account_binding, self._checkpoint = account_binding, checkpoint
            self._pending_operation = self._cleanup_required = True
            try:
                return self._finish_operation(self._request("GET", "/v1/" + operation_name))
            except RuntimeClientError as exc:
                # A matching, completed create Operation was confirmed BEFORE
                # this exact Runtime GET reported absence. An Operation 404 is
                # not absence proof and never reaches this branch.
                if exc.http_status != 404 or self._pending_operation:
                    raise
                self._emit_checkpoint("ABSENCE_CONFIRMED")
                self._cleanup_required = False
                self._runtime_name = None
                return None

    def create_failed_remotely(self):
        """True only when this attempt's create Operation itself finished with
        an error, so no Runtime can still appear after an allowMissing DELETE."""
        with self._lock:
            return (getattr(self, "_create_operation_failed", False) and not self._pending_operation
                    and self._runtime_name is not None)

    def delete_owned_runtime(self):
        with self._lock:
            if self._runtime_name is None:
                raise RuntimeClientError(RuntimeErrorCode.NOT_OWNED)
            # Do not delete a still-pending assignment: it might appear AFTER a
            # successful DELETE. Reconcile known operations first, never guess.
            if self._pending_operation:
                raise RuntimeClientError(RuntimeErrorCode.STATE_UNCERTAIN, cleanup_required=True)
            failure = None
            failure_status = None
            try:
                payload = self._request("DELETE", "/v1beta/" + self._runtime_name,
                                        params={"allowMissing": "true"})
                if payload != {}:
                    failure = RuntimeErrorCode.STATE_UNCERTAIN
            except RuntimeClientError as exc:
                failure = exc.code
                failure_status = exc.http_status
            if failure is not None:
                raise RuntimeClientError(RuntimeErrorCode.DELETE_FAILED, cause_code=failure,
                                         http_status=failure_status, cleanup_required=True)
            self._cleanup_required = False
            self._runtime_name = None
            self._emit_checkpoint("DELETED")
