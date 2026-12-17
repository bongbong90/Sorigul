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


def failure(code, retry=False):
    return EngineError(code, ErrorCategory.INPUT, "오디오 입력을 확인하지 못했습니다.",
                       retryable=retry, diagnostic={"input_error": code})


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
    transient = getattr(exc, "winerror", None) in {32, 33} or exc.errno in {errno.EAGAIN, errno.EBUSY, errno.EIO}
    return failure("INPUT_DISK_FULL" if exc.errno == errno.ENOSPC else "INPUT_ACCESS_ERROR", transient)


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
