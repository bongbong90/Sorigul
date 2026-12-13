import logging
from logging.handlers import RotatingFileHandler
from threading import Lock


_log_lock = Lock()


def write_core_log(directory, level, message):
    try:
        with _log_lock:
            directory.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(directory / "core.log", maxBytes=1024 * 1024,
                                          backupCount=3, encoding="utf-8")
            try:
                handler.emit(logging.LogRecord("core", level, "", 0, message, (), None))
            finally:
                handler.close()
    except OSError:
        pass
