import logging
import logging.handlers
import tempfile
import unittest
from pathlib import Path

from chat_agent import logsetup


class LogSetupTests(unittest.TestCase):
    def setUp(self):
        logsetup.reset()
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        # Runs before the directory cleanup so Windows can delete the open file.
        self.addCleanup(logsetup.reset)
        self.directory = Path(directory.name)

    def test_attaches_one_file_handler_and_writes_records_there(self):
        path = logsetup.setup(directory=self.directory)
        self.assertIsNotNone(path)
        self.assertTrue(path.name.startswith("agent-"))
        self.assertEqual(path.parent, self.directory)

        logging.getLogger("chat_agent.paper_cut").debug("阶段 preflight 启动")
        logging.getLogger("chat_agent.web").debug("审批结果：已批准")

        text = path.read_text(encoding="utf-8")
        self.assertIn("阶段 preflight 启动", text)
        self.assertIn("审批结果：已批准", text)

    def test_setup_is_idempotent_and_reports_the_same_file(self):
        first = logsetup.setup(directory=self.directory)
        second = logsetup.setup(directory=self.directory)
        self.assertEqual(first, second)
        handlers = logging.getLogger("chat_agent").handlers
        self.assertEqual(sum(isinstance(handler, logging.FileHandler) for handler in handlers), 1)

    def test_reset_detaches_every_handler(self):
        logsetup.setup(directory=self.directory)
        logsetup.reset()
        handlers = logging.getLogger("chat_agent").handlers
        self.assertEqual([type(handler) for handler in handlers], [logging.NullHandler])
        self.assertFalse(getattr(logging.getLogger("chat_agent"), "_agent_configured", False))

    def test_console_output_goes_through_a_queue_so_a_stuck_terminal_cannot_block(self):
        blocked = self.directory / "blocked"
        blocked.write_text("not a directory", encoding="utf-8")
        path = logsetup.setup(directory=blocked / "logs")
        self.assertIsNone(path)
        handlers = logging.getLogger("chat_agent").handlers
        self.assertTrue(any(isinstance(handler, logging.handlers.QueueHandler) for handler in handlers))

    def test_a_full_console_backlog_never_blocks_the_caller(self):
        import queue

        path = logsetup.setup(directory=self.directory)
        self.assertIsNotNone(path)
        handler = next(item for item in logging.getLogger("chat_agent").handlers
                       if isinstance(item, logging.handlers.QueueHandler))

        class FullQueue:
            @staticmethod
            def put_nowait(record):
                raise queue.Full

        handler.queue = FullQueue()
        record = logging.LogRecord("chat_agent.test", logging.INFO, __file__, 1, "满队列", None, None)
        handler.handle(record)  # Must return quietly instead of raising Queue.Full.


if __name__ == "__main__":
    unittest.main()
