"""Core-owned, cancellable input copies for Local transcription."""
import errno
import hashlib
import os
import re
import shutil
import stat
import time
import uuid
from contextlib import contextmanager

from src.domain.transcription import EngineError, ErrorCategory
from src.utils.paths import get_app_data_dir

STABLE_INTERVAL = 2.0
STABLE_TIMEOUT = 30.0
INPUT_TIMEOUT = 600.0
BACKOFF = (5, 15)
CHUNK = 1024 * 1024


def failure(code, retry=False, facts=None):
    return EngineError(code, ErrorCategory.INPUT, "오디오 입력을 확인하지 못했습니다.",
                       retryable=retry, diagnostic={"input_error": code, **(facts or {})})


# Windows system error codes (winerror.h).
SHARING_VIOLATION, LOCK_VIOLATION, ACCESS_DENIED, FILE_NOT_FOUND, PATH_NOT_FOUND = 32, 33, 5, 2, 3
_TRANSIENT_ERRNO = {errno.EAGAIN, errno.EBUSY, errno.EIO}
ACCESS_CLASSES = {"TRANSIENT", "NOT_FOUND", "DISK_FULL", "ACCESS_DENIED", "ACCESS_AMBIGUOUS", "UNCLASSIFIED"}
PROBE_RESULTS = {"NOT_RUN", "ACCESSIBLE", "SHARING_VIOLATION", "LOCK_VIOLATION", "TRANSIENT_IO",
                 "ACCESS_DENIED", "NOT_FOUND", "UNCLASSIFIED"}
_RETRY_AFTER_PROBE = {"ACCESSIBLE", "SHARING_VIOLATION", "LOCK_VIOLATION", "TRANSIENT_IO"}


def os_cause(exc):
    """The OSError behind exc: itself or an explicitly wrapped cause.

    Mutagen raises MutagenError(os_error) from os_error. Only explicit
    wrapping (__cause__, first argument) counts; an implicit __context__ may be
    an unrelated error that was already handled."""
    for _ in range(4):
        if isinstance(exc, OSError):
            return exc
        if not isinstance(exc, BaseException):
            return None
        wrapped = exc.args[0] if exc.args and isinstance(exc.args[0], OSError) else None
        exc = exc.__cause__ or wrapped
    return None


def classify_os_error(exc):
    """Class from the reported codes only, never from the message text.

    Python's open()/read() on Windows go through the C runtime, which reports a
    sharing or lock violation as errno EACCES without a winerror: that case is
    ACCESS_AMBIGUOUS, not a confirmed permanent denial."""
    win = getattr(exc, "winerror", None)
    facts = {key: value for key, value in (("os_errno", exc.errno), ("os_winerror", win))
             if type(value) is int}
    if win in (SHARING_VIOLATION, LOCK_VIOLATION) or exc.errno in _TRANSIENT_ERRNO:
        kind = "TRANSIENT"
    elif win in (FILE_NOT_FOUND, PATH_NOT_FOUND) or exc.errno in (errno.ENOENT, errno.ENOTDIR):
        kind = "NOT_FOUND"
    elif exc.errno == errno.ENOSPC:
        kind = "DISK_FULL"
    elif win == ACCESS_DENIED:
        kind = "ACCESS_DENIED"
    elif exc.errno in (errno.EACCES, errno.EPERM):
        kind = "ACCESS_AMBIGUOUS"
    else:
        kind = "UNCLASSIFIED"
    return kind, facts


def probe_read(path):
    """Open path read-only (same sharing as the C runtime) and read one byte.

    Shows only the state at the time of the call. It distinguishes a held
    handle (32) or byte-range lock (33) from an ACL denial (5) now; it is no
    evidence of what caused an earlier failure."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        # GENERIC_READ, FILE_SHARE_READ|FILE_SHARE_WRITE, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
        handle = kernel.CreateFileW(str(path), 0x80000000, 3, None, 3, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            code = ctypes.get_last_error()
        else:
            try:
                buffer, count = ctypes.create_string_buffer(1), wintypes.DWORD()
                code = 0 if kernel.ReadFile(handle, buffer, 1, ctypes.byref(count), None) else ctypes.get_last_error()
            finally:
                kernel.CloseHandle(handle)
        result = {0: "ACCESSIBLE", SHARING_VIOLATION: "SHARING_VIOLATION", LOCK_VIOLATION: "LOCK_VIOLATION",
                  ACCESS_DENIED: "ACCESS_DENIED", FILE_NOT_FOUND: "NOT_FOUND",
                  PATH_NOT_FOUND: "NOT_FOUND"}.get(code, "UNCLASSIFIED")
        return result, code
    try:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.read(descriptor, 1)
        finally:
            os.close(descriptor)
    except OSError as exc:
        kind = classify_os_error(exc)[0]
        return {"TRANSIENT": "TRANSIENT_IO", "NOT_FOUND": "NOT_FOUND", "ACCESS_AMBIGUOUS": "ACCESS_DENIED",
                "ACCESS_DENIED": "ACCESS_DENIED"}.get(kind, "UNCLASSIFIED"), exc.errno or 0
    return "ACCESSIBLE", 0


def access_facts(exc, path=None, probe=None):
    """Retry decision and diagnostics for an input read failure.

    exc is an OSError, or None when only a reader's text says "Permission
    denied" (FFmpeg reports sharing, lock and ACL denials alike). An ambiguous
    denial is retried only if a read-only probe of path now shows a sharing or
    lock violation, or no longer reproduces the denial; a probe that shows
    ACCESS_DENIED, NOT_FOUND or anything unknown keeps it a final failure."""
    kind, facts = classify_os_error(exc) if exc is not None else ("ACCESS_AMBIGUOUS", {})
    facts.update(access_class=kind, probe_result="NOT_RUN")
    retry = kind == "TRANSIENT"
    if kind == "ACCESS_AMBIGUOUS" and path is not None:
        try:
            result, code = (probe or probe_read)(path)
        except (OSError, ValueError, AttributeError):
            result, code = "UNCLASSIFIED", None
        facts["probe_result"] = result
        if type(code) is int:
            facts["probe_code"] = code
        retry = result in _RETRY_AFTER_PROBE
    facts["retryable"] = retry
    return facts


def check(token, deadline):
    token.raise_if_requested()
    if time.monotonic() >= deadline:
        raise failure("INPUT_TIMEOUT")


def wait(seconds, token, deadline):
    until = time.monotonic() + seconds
    while True:
        check(token, deadline)
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


def signature(info):
    if not stat.S_ISREG(info.st_mode):
        raise failure("INPUT_NOT_REGULAR")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def digest(stream, token, deadline, target=None):
    value = hashlib.sha256()
    while True:
        check(token, deadline)
        data = stream.read(CHUNK)
        if not data:
            return value.hexdigest()
        if target is not None:
            target.write(data)
        value.update(data)


def verify(source, identity, token, deadline):
    try:
        with source.open("rb") as stream:
            if (signature(os.fstat(stream.fileno())) != identity[0]
                    or digest(stream, token, deadline) != identity[1]
                    or signature(source.stat()) != identity[0]):
                raise failure("SOURCE_CHANGED")
    except OSError as exc:
        raise access_error(exc) from exc


def access_error(exc):
    facts = access_facts(exc, exc.filename if isinstance(exc.filename, (str, os.PathLike)) else None)
    retry = facts.pop("retryable")
    return failure("INPUT_DISK_FULL" if facts["access_class"] == "DISK_FULL" else "INPUT_ACCESS_ERROR", retry, facts)


def prepare(source, dest, known, token, deadline):
    first = signature(source.stat())
    stop = time.monotonic() + STABLE_TIMEOUT
    while True:
        wait(STABLE_INTERVAL, token, deadline)
        current = signature(source.stat())
        if current == first:
            break
        if time.monotonic() >= stop:
            raise failure("INPUT_UNSTABLE", True)
        first = current
    if known and current != known[0]:
        raise failure("SOURCE_CHANGED")
    if shutil.disk_usage(dest.parent).free < current[2]:
        raise failure("INPUT_DISK_FULL")
    with source.open("rb") as stream, dest.open("xb") as output:
        if signature(os.fstat(stream.fileno())) != current:
            raise failure("INPUT_UNSTABLE", True)
        value = digest(stream, token, deadline, output)
    identity = (current, value)
    if known and identity != known:
        raise failure("SOURCE_CHANGED")
    if current != signature(source.stat()):
        raise failure("SOURCE_CHANGED" if known else "INPUT_UNSTABLE", not known)
    with dest.open("rb") as staged:
        if dest.stat().st_size != current[2] or digest(staged, token, deadline) != value:
            raise failure("STAGING_MISMATCH", True)
    try:
        verify(source, identity, token, deadline)
    except EngineError as exc:
        if known is None and exc.code == "SOURCE_CHANGED":
            raise failure("INPUT_UNSTABLE", True) from exc
        raise
    return identity


def plain(path):
    return not path.is_symlink() and not getattr(path, "is_junction", lambda: False)() and not (
        getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def lock(stream):
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def is_staged_input(path):
    root = get_app_data_dir() / "local-input"
    return (path.is_absolute() and path.name == "input.mp3" and path.parent.parent == root
            and re.fullmatch(r"attempt-[1-9][0-9]*-[a-f0-9]{32}", path.parent.name) is not None
            and path.resolve() == path and path.is_file())


def sweep(root):
    # A marker encodes the creating process. Only remove abandoned, flat
    # attempt directories with an exact marker and known input filename.
    until = time.monotonic() + 0.25
    for path in root.glob("attempt-*"):
        if time.monotonic() >= until:
            break
        try:
            match = re.fullmatch(r"attempt-([1-9][0-9]*)-([a-f0-9]{32})", path.name)
            if not match or not plain(path):
                continue
            marker = path / "owner"
            if not plain(marker) or marker.stat().st_size != 32:
                continue
            with marker.open("r+b") as lease:
                lock(lease)
                if lease.read() != match[2].encode():
                    continue
                # No new worker ever adopts an existing UUID directory.
            cleanup(path)
        except OSError:
            continue


def cleanup(path):
    if path.resolve() != path.absolute() or not plain(path) or not plain(path.parent):
        return False
    marker = path / "owner"
    if not plain(marker) or marker.stat().st_size != 32 or marker.read_bytes() != path.name[-32:].encode():
        return False
    files = list(path.iterdir())
    if any(p.name not in {"input.mp3", "owner"} or not plain(p) or not p.is_file() for p in files):
        return False
    (path / "input.mp3").unlink(missing_ok=True)
    (path / "owner").unlink(missing_ok=True)
    path.rmdir()
    return True


@contextmanager
def attempt(event):
    root = get_app_data_dir() / "local-input"
    if os.name == "nt":
        from ctypes import windll
        if windll.kernel32.GetDriveTypeW(str(root.anchor)) != 3:  # DRIVE_FIXED
            raise failure("STAGING_PATH_INVALID")
    if root.resolve() != root.absolute():
        raise failure("STAGING_PATH_INVALID")
    root.mkdir(parents=True, exist_ok=True)
    sweep(root)
    key = uuid.uuid4().hex
    path = root / f"attempt-{os.getpid()}-{key}"
    path.mkdir()
    try:
        with (path / "owner").open("x+b") as lease:
            lock(lease)
            lease.write(key.encode())
            lease.flush()
            yield path / "input.mp3"
    finally:
        try:
            cleaned = cleanup(path)
        except OSError:
            cleaned = False
        if not cleaned:
            event("warning", "Local", f"staging 정리 보류 {key}")
