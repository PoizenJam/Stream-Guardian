"""
Persistent app log and safety net for unexpected errors.

- Everything shown in the Log tab is also written to a rolling log file:
  %APPDATA%\\StreamGuardian\\logs\\streamguardian.log (1 MB x 5 files).
- install_error_handlers() replaces sys.excepthook and threading.excepthook.
  PyQt6 calls qFatal() (closing the app) on an exception that escapes a slot
  unless sys.excepthook has been replaced, so with this in place an unknown
  bug becomes a logged traceback and a message instead of a dead app
  mid-stream.
"""
import logging
import os
import sys
import threading
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

LOGGER_NAME = "StreamGuardian"
LOG_FILE_NAME = "streamguardian.log"

_log_path = None


def setup_file_log(config_dir) -> Path:
    """Start the rolling log file. Returns its path (or None if it can't be
    created; the app still runs, just without a file)."""
    global _log_path
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    log_dir = Path(config_dir) / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_dir / LOG_FILE_NAME, maxBytes=1_000_000,
                                      backupCount=5, encoding="utf-8")
    except OSError:
        _log_path = None
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                           datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    _log_path = log_dir / LOG_FILE_NAME
    return _log_path


def log_path():
    return _log_path


def write(message: str, level: int = logging.INFO):
    logging.getLogger(LOGGER_NAME).log(level, message)


def recent_lines(count: int = 300) -> list:
    """Last `count` lines of the current log file (empty if none)."""
    if not _log_path or not _log_path.exists():
        return []
    try:
        with open(_log_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-count:]
    except OSError:
        return []


class ErrorReporter(QObject):
    """Delivers unexpected errors to the GUI thread, whichever thread they
    happened on (engine, ingest poller, worker threads)."""
    error = pyqtSignal(str, str)  # one-line summary, full traceback


_reporter = None


def install_error_handlers() -> ErrorReporter:
    """Log uncaught exceptions instead of letting PyQt6 close the app."""
    global _reporter
    _reporter = ErrorReporter()

    def report(exc_type, exc, tb, where: str):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        summary = f"{exc_type.__name__}: {exc}" + (f" (in {where})" if where else "")
        write(f"UNEXPECTED ERROR {summary}\n{text}", logging.ERROR)
        try:
            _reporter.error.emit(summary, text)
        except RuntimeError:
            pass  # app shutting down
        if sys.stderr:
            sys.stderr.write(text)

    sys.excepthook = lambda t, e, tb: report(t, e, tb, "")
    threading.excepthook = lambda args: report(
        args.exc_type, args.exc_value, args.exc_traceback,
        args.thread.name if args.thread else "thread",
    )
    return _reporter


def redact_paths(text: str) -> str:
    """Replace the user's home folder and user name in text. The Windows user
    folder name is often a real name; diagnostics shouldn't carry it."""
    home = os.path.expanduser("~")
    user = os.path.basename(home.rstrip("\\/"))
    if home and len(home) > 3:
        text = text.replace(home, "%USERPROFILE%")
        text = text.replace(home.replace("\\", "/"), "%USERPROFILE%")
        text = text.replace(home.replace("\\", "\\\\"), "%USERPROFILE%")
    if user and len(user) >= 3:
        text = text.replace(user, "<user>")
    return text
