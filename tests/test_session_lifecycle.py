import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.memory import MemoryError, MemoryStore, format_goal


def turn(question):
    return [{"role": "user", "content": question}, {"role": "assistant", "content": "已完成"}]


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.store = MemoryStore(Path(folder.name) / "memory")
        self.source = self.store.create_session()

    def test_branch_copies_raw_goal_and_episodes_and_then_diverges(self):
        self.source.save_turn(0, turn("母本问题"), format_goal({"goal": "母本目标"}))
        self.source.compact(self.source.snapshot(), 1, lambda *_: "母本情景")
        branch = self.store.branch_session("1")
        self.assertEqual(branch.snapshot(), self.source.snapshot())
        self.assertEqual([entry["parent_id"] for entry in self.store.list_sessions()], [None, self.source.id])
        self.assertEqual((self.source.raw / "00000001.json").read_bytes(), (branch.raw / "00000001.json").read_bytes())
        branch.save_turn(1, turn("分支问题"), format_goal({"goal": "分支目标"}))
        branch.compact(branch.snapshot(), 1, lambda *_: "分支情景")
        self.assertEqual(self.source.snapshot().last_turn, 1)
        self.assertIn("母本目标", self.source.snapshot().goal)
        self.assertNotIn("分支", self.source.snapshot().summary)
        self.store.delete_session(self.source.id)
        self.assertEqual(self.store.open_session(branch.id).snapshot().last_turn, 2)
        self.assertEqual(self.store.list_sessions()[0]["parent_id"], self.source.id)

    def test_branch_keeps_the_name_and_workspace_of_its_source(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        workspace = Path(folder.name) / "workspace"
        workspace.mkdir()
        source = self.store.create_session(title="赛程整理", workspace=str(workspace))
        branch = self.store.branch_session(source.id)
        self.assertEqual(branch.info()["parent_id"], source.id)
        self.assertEqual(branch.info()["title"], "赛程整理")
        self.assertEqual(branch.info()["workspace"], str(workspace.resolve()))
        self.store.update_session(branch.id, title="分支改名", workspace=str(folder.name))
        self.assertEqual(branch.info()["title"], "分支改名")
        self.assertEqual(branch.info()["workspace"], str(Path(folder.name).resolve()))
        self.assertEqual(self.store.open_session(source.id).info()["title"], "赛程整理")

    def test_delete_removes_from_index_and_rejects_stale_handle_without_reusing_id(self):
        self.source.save_turn(0, turn("保留于本地回收站"))
        last = self.store.create_session()
        self.store.delete_session(last.id)
        self.store.delete_session(self.source.id)
        self.assertEqual(self.store.list_sessions(), [])
        self.assertNotIn("sessions/01/", (self.store.root / "INDEX.md").read_text(encoding="utf-8"))
        self.assertEqual(len(list(self.store.trash.glob("01-*/raw/00000001.json"))), 1)
        with self.assertRaisesRegex(MemoryError, "没有找到会话"):
            self.source.save_turn(1, turn("写不到已删除会话"))
        self.assertEqual(self.store.create_session().id, "03")

    def test_branch_limit_does_not_publish_partial_copy(self):
        self.source.save_turn(0, turn("母本问题"))
        with patch("chat_agent.memory.MAX_BRANCH_BYTES", 10):
            with self.assertRaisesRegex(MemoryError, "复制上限"):
                self.store.branch_session(self.source.id)
        self.assertEqual([entry["id"] for entry in self.store.list_sessions()], [self.source.id])
        self.assertFalse(list(self.store.sessions.glob(".session-stage-*")))
