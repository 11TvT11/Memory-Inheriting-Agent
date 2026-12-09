"""Console and file diagnostics for the local Agent.

The web server runs inside the console window opened by start_web.cmd, so a
plain log line is visible without any extra tooling. Every line is also written
to logs/agent-YYYYMMDD.log with DEBUG detail, which is what to send when a step
appears to hang.

The console is written through a queue on a background thread. A console in
QuickEdit selection mode stops accepting output and blocks the writing thread
until the selection is cleared; without the queue that would freeze the whole
conversation, which looks exactly like a hung tool.
"""

import logging
import logging.handlers
import queue
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "logs"
NAME = "chat_agent"
CONSOLE_FORMAT = "%(asctime)s %(levelname)-5s %(name)s | %(message)s"
FILE_FORMAT = "%(asctime)s %(levelname)-7s %(threadName)s %(name)s | %(message)s"
CONSOLE_BACKLOG = 500

_listener = None


class _DropQueueHandler(logging.handlers.QueueHandler):
    """Enqueue without ever blocking the caller when the console is stuck."""

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


def setup(verbose=False, directory=None):
    """Attach console and file handlers once; return the log file path."""
    logger = logging.getLogger(NAME)
    if getattr(logger, "_agent_configured", False):
        return getattr(logger, "_agent_log_path", None)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    path = None
    try:
        target = Path(directory) if directory is not None else LOG_DIR
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"agent-{datetime.now():%Y%m%d}.log"
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter(FILE_FORMAT))
        # Registered first: the file must keep working even if the console stalls.
        logger.addHandler(handler)
    except OSError:
        path = None
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter(CONSOLE_FORMAT, "%H:%M:%S"))
    backlog = queue.Queue(maxsize=CONSOLE_BACKLOG)
    queued = _DropQueueHandler(backlog)
    queued.setLevel(console.level)
    global _listener
    _listener = logging.handlers.QueueListener(backlog, console, respect_handler_level=True)
    _listener.start()
    logger.addHandler(queued)
    if path is None:
        logger.warning("无法创建日志文件，仅输出到控制台。")
    logger._agent_configured = True
    logger._agent_log_path = path
    return path


def reset():
    """Detach every handler; used by tests so logging state cannot leak."""
    global _listener
    logger = logging.getLogger(NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        if not isinstance(handler, logging.NullHandler):
            try:
                handler.close()
            except Exception:
                pass
    if _listener is not None:
        try:
            _listener.stop()
        except Exception:
            pass
        _listener = None
    logger.addHandler(logging.NullHandler())
    logger._agent_configured = False
    logger._agent_log_path = None
