"""
Logging utilities for the trading bot.

Every handler on the root logger redacts secrets (registered secret values plus
secret-looking patterns) from the fully formatted record, including tracebacks.
Log files are created owner-only (0600) in an owner-only (0700) directory.
"""

import logging
import os
from datetime import datetime
from pathlib import Path

from utils.validators import redact


class SanitizingFormatter(logging.Formatter):
    """Formatter that redacts secrets from the final message (incl. exc_info)."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def _private_file_handler(path: Path) -> logging.FileHandler:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)
    return logging.FileHandler(path, encoding='utf-8')


def setup_logger(
    log_dir: Path = Path("logs"),
    level: str = "INFO",
    console_output: bool = True,
    max_log_files: int = 30,
) -> logging.Logger:
    """
    Configure the root logger so every module (and the Coinbase SDK) logs
    through the sanitizing formatter.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(log_dir, 0o700)
    except OSError:
        pass

    if max_log_files > 0:
        _cleanup_old_logs(log_dir, max_log_files)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_filename = log_dir / f"trading_bot_{timestamp}.log"
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    formatter = SanitizingFormatter(
        fmt='%(asctime)s | %(levelname)s | %(threadName)s | %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )

    root = logging.getLogger()
    root.setLevel(numeric_level)
    root.handlers.clear()

    file_handler = _private_file_handler(log_filename)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    if console_output:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)

    quiet_third_party(numeric_level)

    logger = logging.getLogger('bot')
    logger.info("=" * 60)
    logger.info("TRADING BOT SESSION STARTED")
    logger.info(f"Log file: {log_filename}")
    logger.info("=" * 60)
    return logger


def quiet_third_party(level: int = logging.INFO) -> None:
    """
    The Coinbase SDK attaches its own unsanitized console handler to its
    loggers at import time. Remove those so SDK output only goes through the
    root logger's redacting handlers, and keep third-party libraries quiet.
    """
    quiet_level = max(level, logging.WARNING)
    for name in list(logging.root.manager.loggerDict):
        if name.split('.')[0] in ('coinbase', 'websockets', 'urllib3'):
            lib_logger = logging.getLogger(name)
            lib_logger.handlers.clear()
            lib_logger.propagate = True
            lib_logger.setLevel(quiet_level)


def setup_stderr_logging(level: int = logging.WARNING) -> None:
    """Redacting stderr-only logging (no log file), for quick one-off commands."""
    handler = logging.StreamHandler()
    handler.setFormatter(SanitizingFormatter('%(levelname)s | %(message)s'))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    quiet_third_party(level)


def _cleanup_old_logs(log_dir: Path, max_files: int) -> None:
    """Remove oldest log files, keeping room for the one about to be created."""
    log_files = sorted(log_dir.glob("trading_bot_*.log"), key=lambda p: p.stat().st_mtime)
    excess = len(log_files) - max_files + 1
    for log_file in log_files[:max(0, excess)]:
        try:
            log_file.unlink()
        except OSError:
            pass
