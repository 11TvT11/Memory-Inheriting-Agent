import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.agent import ExecutionAgent, ChatError, GOAL_TOOL, SUMMARY_PROMPT
from chat_agent.context_manager import ContextManager
from chat_agent.memory import MemoryError, MemoryStore, format_goal

# 生产环境使用 1M token 的输入预算。
# 测试时刻意缩小窗口，以少量输入触发压缩。
TEST_WINDOW = 10_000


def turn(question, answer):
    return [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]


def completion(answer):
    return {"content": answer, "tool_calls": []}


def goal_call(goal, **kwargs):
    return {"content": None, "tool_calls": [{
        "id": "goal_1", "type": "function",
        "function": {"name": "save_session_goal", "arguments": json.dumps(dict(goal=goal, **kwargs))},
    }]}


class MemoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "memory"
        self.store = MemoryStore(self.root)
        self.session = self.store.create_session()
        self.agent = ExecutionAgent("test-key", session=self.session)
        window = patch("chat_agent.agent.INPUT_BUDGET", TEST_WINDOW)
        window.start()
        self.addCleanup(window.stop)

    def test_goal_tool_updates_markdown_and_reopens_only_the_selected_session(self):
        notices = []
        with patch.object(self.agent, "_completion", side_effect=[
            goal_call("提取冠军赛选手数据", constraints=["仅使用本地快照"]), completion("好的。"),
        ]) as send:
            self.agent.reply("目标是从本地快照提取冠军赛数据。", on_notice=notices.append)
        self.assertIn(GOAL_TOOL, send.call_args_list[0].args[2])
        self.assertEqual(len(notices), 1)
        self.assertIn("目标记忆已更新", notices[0])
        self.assertIn("仅使用本地快照", self.session.goal_file.read_text(encoding="utf-8"))
        self.assertEqual(self.session.snapshot().last_turn, 1)

        reopened = MemoryStore(self.root)
        new_id = reopened.create_session().id
        self.assertEqual((self.session.id, new_id), ("01", "02"))
        resumed = ExecutionAgent("test-key", session=reopened.open_session("1"))
        with patch.object(resumed, "_completion", return_value=completion("继续。")) as send:
            resumed.reply("我们做到哪了？")
        messages = send.call_args.args[0]
        self.assertIn("提取冠军赛选手数据", messages[1]["content"])
        saved_turn = json.loads((self.session.raw / "00000001.json").read_text(encoding="utf-8"))
        self.assertEqual(messages[2:], saved_turn + [{"role": "user", "content": "我们做到哪了？"}])
        self.assertEqual([item["role"] for item in saved_turn], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(reopened.open_session(new_id).snapshot().turns, [])
        index = (self.root / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("sessions/01/goal.md", index)
        self.assertIn("sessions/01/raw/00000002.json", index)
        self.assertIn("sessions/02/goal.md", index)

    def test_incomplete_turn_does_not_commit_a_staged_goal(self):
        with patch.object(self.agent, "_completion", side_effect=[goal_call("改用本地文件"), ChatError("连接中断")]):
            with self.assertRaisesRegex(ChatError, "连接中断"):
                self.agent.reply("新目标改用本地文件。")
        self.assertEqual(self.session.snapshot().goal, "")
        self.assertEqual(self.session.snapshot().last_turn, 0)

    def test_goal_rejects_credentials_and_invalid_fields(self):
        for args in ({"goal": "sk-abcdefghijklmnopqrstuvwxyz"}, {"goal": "使用 test-key"},
                     {"goal": "不合法", "status": []}, {"goal": "换\n行"}, {"goal": "测试", "file": "foo.md"}):
            with self.subTest(args=args), self.assertRaises(MemoryError):
                format_goal(args, "test-key")

    def test_eleventh_turn_is_compacted_without_splitting_off_tool_results(self):
        older = turn("第一轮", "已提取。")
        older[1:1] = [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "table_1", "type": "function", "function": {
                "name": "extract_web_table", "arguments": '{"url":"https://www.vlr.gg/event/stats/42"}',
            }}]},
            {"role": "tool", "tool_call_id": "table_1", "content": '{"row_count":40}'},
        ]
        self.session.save_turn(0, older)
        for count in range(1, 10):
            self.session.save_turn(count, turn(f"旧问题 {count}", "旧回复"))
        # 生产环境主要按输入预算压缩，此处调低轮次上限以测试滑动窗口。
        with patch("chat_agent.agent.RECENT_TURNS", 10), \
                patch.object(self.agent, "_completion", side_effect=[completion("第十一轮已完成。"), completion("# 情景摘要\n表格共 40 行。")] ) as send:
            self.agent.reply("第十一轮")
        summary_messages, _, summary_tools = send.call_args.args
        self.assertEqual(summary_messages[0]["content"], SUMMARY_PROMPT)
        self.assertEqual(summary_tools, [])
        self.assertEqual(json.loads(summary_messages[1]["content"])["turns"], [[1, older]])
        snapshot = self.session.snapshot()
        self.assertEqual(snapshot.compacted_through, 1)
        self.assertEqual([number for number, _ in snapshot.turns], list(range(2, 12)))
        self.assertIn("表格共 40 行", snapshot.summary)
        self.assertEqual(json.loads((self.session.raw / "00000001.json").read_text(encoding="utf-8")), older)
        self.assertIn("sessions/01/episodes/00000001-00000001.md", (self.root / "INDEX.md").read_text(encoding="utf-8"))

    def test_budget_overflow_compacts_all_completed_turns_but_keeps_new_user_text(self):
        for count in range(10):
            self.session.save_turn(count, turn(f"历史问{count}：" + "旧" * 730, "历史回复"))
        with patch.object(self.agent, "_completion", side_effect=[completion("# 摘要\n历史十轮。"), completion("新的完整回答。")]) as send:
            self.agent.reply("当前问题原样保留。")
        summary, answer = send.call_args_list
        self.assertEqual(len(json.loads(summary.args[0][1]["content"])["turns"]), 10)
        messages, _, tools = answer.args
        self.assertEqual(len(messages), 3)
        self.assertIn("历史十轮", messages[1]["content"])
        self.assertEqual(messages[-1], {"role": "user", "content": "当前问题原样保留。"})
        self.assertLessEqual(ContextManager._input_size(messages, tools), TEST_WINDOW)
        self.assertEqual(self.session.snapshot().compacted_through, 10)
        self.assertEqual(len(list(self.session.raw.glob("*.json"))), 11)

    def test_summarizer_failure_keeps_archive_and_retries_on_next_turn(self):
        for count in range(10):
            self.session.save_turn(count, turn(f"问题 {count}", "回复"))
        notices = []
        with patch("chat_agent.agent.RECENT_TURNS", 10), \
                patch.object(self.agent, "_completion", side_effect=[completion("已答复"), ChatError("摘要请求断开")]):
            self.assertEqual(self.agent.reply("第十一轮", on_notice=notices.append), "已答复")
        self.assertEqual(self.session.snapshot().last_turn, 11)
        self.assertEqual(self.session.snapshot().compacted_through, 0)
        self.assertIn("情景压缩未完成", notices[0])
        with patch("chat_agent.agent.RECENT_TURNS", 10), \
                patch.object(self.agent, "_completion", side_effect=[completion("首轮摘要"), completion("第十二轮回复"), completion("前两轮摘要")]):
            self.agent.reply("第十二轮")
        self.assertEqual(self.session.snapshot().compacted_through, 2)
        self.assertEqual(len(list(self.session.raw.glob("*.json"))), 12)

    def test_many_turns_stay_in_context_when_under_the_window(self):
        for count in range(12):
            self.session.save_turn(count, turn(f"问题 {count}", "回答"))
        with patch.object(self.agent, "_completion", return_value=completion("继续。")) as send:
            self.agent.reply("继续")
        self.assertEqual(self.session.snapshot().compacted_through, 0)
        self.assertIn("问题 0", json.dumps(send.call_args.args[0], ensure_ascii=False))

    def test_summary_can_be_reduced_for_current_window_without_overwriting_memory(self):
        from chat_agent.agent import BASE_TOOLS, MEMORY_PROMPT, WorkingContext, _system_prompt

        self.session.save_turn(0, turn("过去的问题", "过去的回答"))
        self.session.compact(self.session.snapshot(), 1, lambda *_: "旧" * 2400)
        snapshot = self.session.snapshot()
        prompt = _system_prompt()
        tools = [*BASE_TOOLS, GOAL_TOOL]
        plain_tokens = ContextManager._input_size([{"role": "system", "content": prompt + "\n\n" + MEMORY_PROMPT}], tools)
        question = {"role": "user", "content": "文" * (TEST_WINDOW - plain_tokens - 900)}
        working = WorkingContext()
        context = ContextManager(self.session, "test-key", self.agent._completion, TEST_WINDOW, 10000)
        with patch.object(context, "_merge_work", return_value="上次确认了来源。") as merge:
            for _ in range(2):
                _, messages = context.prepare_context(snapshot, [question], tools, prompt, working)
                self.assertEqual(messages[-1], question)
                self.assertIn("上次确认了来源", messages[1]["content"])
            merge.assert_called_once_with("", snapshot.summary, "已有情景记忆", 450)
        self.assertEqual(self.session.snapshot().summary, snapshot.summary)

    def test_long_question_is_compressed_in_slices_but_archived_in_full(self):
        question = "请分析我的资料。" + "问" * TEST_WINDOW + "保留最后条件"
        fragments = []

        def complete(messages, _, tools, max_tokens=None):
            if max_tokens:
                data = json.loads(messages[-1]["content"])
                if data["material_type"] == "用户本轮的完整请求":
                    fragments.append(data["fragment"])
                    self.assertLess(ContextManager._input_size(messages, tools), TEST_WINDOW)
                    return completion("请分析资料；保留最后条件。")
                return completion("本轮分析了资料，保留最后条件。")
            self.assertEqual(messages[-1]["content"], "请分析资料；保留最后条件。")
            return completion("分析完毕。")

        with patch.object(self.agent, "_completion", side_effect=complete):
            self.assertEqual(self.agent.reply(question), "分析完毕。")
        self.assertEqual("".join(fragments), question)
        saved = json.loads((self.session.raw / "00000001.json").read_text(encoding="utf-8"))
        self.assertEqual(saved[0]["content"], question)
        self.assertIn("保留最后条件", self.session.snapshot().summary)

    @patch("chat_agent.tool_registry.read_schedule")
    def test_tool_overflow_compresses_current_work_and_persists_only_in_current_session(self, read_schedule):
        question = "去号角看看这几天的比赛赛程"
        result = {"source": "VLR.gg", "matches": "赛" * (TEST_WINDOW + 200), "verified": "12月7日 15:00 FPX"}
        read_schedule.return_value = result
        original = {"role": "assistant", "content": None, "tool_calls": [{"id": "matches", "type": "function",
                    "function": {"name": "read_schedule", "arguments": "{}"}}]}
        seen = []

        def complete(messages, _, tools, max_tokens=None):
            if max_tokens:
                data = json.loads(messages[-1]["content"])
                seen.append(data["material_type"])
                return completion("VLR 核实 12月7日 15:00 FPX。")
            if not seen:
                return original
            self.assertEqual(messages[-1], {"role": "user", "content": question})
            self.assertFalse(any(item["role"] == "tool" or item.get("tool_calls") for item in messages))
            self.assertIn("FPX", messages[1]["content"])
            self.assertLessEqual(ContextManager._input_size(messages, tools), TEST_WINDOW)
            return completion("赛程：12月7日 15:00 FPX。")

        notices = []
        with patch.object(self.agent, "_completion", side_effect=complete):
            self.assertIn("FPX", self.agent.reply(question, on_notice=notices.append))
        self.assertIn("本轮已执行的工具和返回结果", seen)
        self.assertIn("已经完成的本轮对话", seen)
        self.assertIn("自动压缩", notices[0])
        self.assertEqual(json.loads((self.session.raw / "00000001.json").read_text(encoding="utf-8"))[2]["content"],
                         json.dumps(result, ensure_ascii=False))
        self.assertIn("FPX", self.store.open_session(self.session.id).snapshot().summary)
        other = self.store.create_session()
        self.assertEqual(other.snapshot().summary, "")
        with patch.object(self.agent, "_completion", return_value=completion("延续回复。")) as send:
            self.agent.reply("继续")
        self.assertIn("FPX", send.call_args.args[0][1]["content"])
