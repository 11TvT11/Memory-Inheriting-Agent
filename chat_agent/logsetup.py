"""本地助手的控制台和文件日志。

网页服务运行在 start_web.cmd 打开的控制台窗口中，
可直接在该窗口查看日志。
日志文件 logs/agent-YYYYMMDD.log 还会记录 DEBUG 级别的细节，
排查某个步骤卡住的问题时可提供相关日志片段。

控制台输出经队列交给后台线程写入。
在快速编辑模式下选中文字后，控制台会暂停接收输出，
写入线程会一直阻塞到取消选择。
如果没有队列隔离，整个会话都会停住，看起来就像工具失去响应。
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
    """以非阻塞方式入队，避免控制台卡住时阻塞调用方。"""

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


def setup(verbose=False, directory=None):
    """只安装一次控制台和文件日志处理器，返回日志文件路径。"""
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
        # 先注册文件处理器，确保控制台阻塞时仍能写入日志文件。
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
    """移除所有日志处理器，避免测试之间相互影响。"""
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
