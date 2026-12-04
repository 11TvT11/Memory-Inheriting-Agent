import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.agent import ChatAgent
from chat_agent.memory import MemoryStore
from chat_agent.schedule_answer import supplemental_schedule_answer
from chat_agent.web import read_transcript


def call(name, key):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": "{}"}}


def tool(key, content):
    return {"role": "tool", "tool_call_id": key, "content": json.dumps(content, ensure_ascii=False)}


def tool_batch(name, key, result):
    return [{"role": "assistant", "content": None, "tool_calls": [call(name, key)]}, tool(key, result)]


PRIMARY = {"source_url": "https://web.haojiao.cc/", "matched_count": 22, "unverified_dates": ["2026-12-07"],
           "matches": [{"date": "2026-12-03", "time": "18:30", "teams": ["甲队", "乙队"], "event": "中国预选赛"},
                       {"date": "2026-12-06", "time": "09:00", "teams": ["丙队", "丁队"], "event": "区域决赛"}]}
VLR = {"source_url": "https://www.vlr.gg/matches", "timezone": "Asia/Shanghai (UTC+08:00)", "matches": [
    {"start": "2026-12-07T11:30+08:00", "teams": ["补查甲", "补查乙"], "event": "VLR 比赛"},
    {"start": "2026-12-03T18:30+08:00", "teams": ["不要重复", "不要覆盖"], "event": "重叠日期"},
]}


class ScheduleAnswerTests(unittest.TestCase):
    def assert_combined(self, answer):
        self.assertIn("2026-12-03 18:30  甲队 vs 乙队", answer)
        self.assertIn("2026-12-06 09:00  丙队 vs 丁队", answer)
        self.assertIn("2026-12-07 11:30  补查甲 vs 补查乙", answer)
        self.assertLess(answer.index("甲队"), answer.index("补查甲"))
        self.assertIn("页面原时间，未标注时区", answer)
        self.assertIn("北京时间（UTC+8）", answer)
        self.assertIn("2 条预览", answer)
        self.assertNotIn("不要覆盖", answer)

    def test_failed_fallback_keeps_primary_schedule(self):
        first = tool_batch("read_haojiao_schedule", "primary", PRIMARY)
        self.assertIsNone(supplemental_schedule_answer(first))
        answer = supplemental_schedule_answer(first + tool_batch("read_schedule", "supp", {"error": "连接异常"}))
        self.assertIn("甲队 vs 乙队", answer)
        self.assertIn("仍未核实的日期：2026-12-07", answer)

    def test_history_recovers_original_schedule_without_rewriting_archive(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            session = MemoryStore(Path(tmp) / "memory").create_session()
            session.save_turn(0, [{"role": "user", "content": "帮我看近期比赛"},
                                  *tool_batch("read_haojiao_schedule", "primary", PRIMARY),
                                  *tool_batch("read_schedule", "supp", VLR),
                                  {"role": "assistant", "content": "旧回答：只有补查甲。"}])
            archive = session.raw / "00000001.json"
            original = archive.read_bytes()
            messages, truncated = read_transcript(session)
            self.assertFalse(truncated)
            self.assert_combined(messages[-1]["content"])
            self.assertEqual(archive.read_bytes(), original)

    def test_agent_streams_and_saves_both_sources_even_after_tool_context_is_compacted(self):
        result = dict(PRIMARY, padding="附" * 9000)
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            session = MemoryStore(Path(tmp) / "memory").create_session()
            agent = ChatAgent("test-key", session=session)
            chunks, seen = [], []
            def complete(messages, emit, tools, max_tokens=None):
                if max_tokens is not None:
                    return {"content": "编号 7 未覆盖的日期需补查。"}
                seen.append(messages)
                if len(seen) == 1:
                    return {"content": None, "tool_calls": [call("read_haojiao_schedule", "primary")]}
                if len(seen) == 2:
                    self.assertNotIn("甲队", json.dumps(messages, ensure_ascii=False))
                    emit("先整理号角，再补查。")
                    return {"content": "先整理号角，再补查。", "tool_calls": [call("read_schedule", "supp")]}
                emit("只有补查数据。")
                return {"content": "只有补查数据。"}
            # Production uses a 10M window; shrink it here so the oversized tool
            # result must be compressed while still leaving room for an answer.
            with patch("chat_agent.agent.INPUT_BUDGET", 11_000), \
                    patch.object(agent, "_completion", side_effect=complete), \
                    patch.object(agent, "_run_tool", side_effect=[result, VLR]):
                answer = agent.reply("帮我看近期比赛", on_chunk=chunks.append)
            self.assert_combined(answer)
            self.assertTrue("".join(chunks).endswith(answer))
            self.assertNotIn("只有补查数据", "".join(chunks))
            self.assert_combined(read_transcript(session)[0][-1]["content"])
            raw = json.loads((session.raw / "00000001.json").read_text(encoding="utf-8"))
            self.assertEqual(raw[-1]["content"], answer)
