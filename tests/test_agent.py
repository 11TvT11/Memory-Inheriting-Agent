import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from chat_agent.agent import (API_URL, BASE_TOOLS, DEFAULT_MODEL, SYSTEM_PROMPT, ExecutionAgent, ChatError,
                              DsmlStreamFilter, parse_dsml_calls, strip_dsml)
from chat_agent.memory import MemoryError as SessionError, MemoryStore
from chat_agent.table_tools import TableError


def event(delta, finish_reason=None):
    body = {"choices": [{"delta": delta, "finish_reason": finish_reason}]}
    return ("data: " + json.dumps(body, ensure_ascii=False) + "\n\n").encode("utf-8")


def response(text, calls=None):
    data = event({"role": "assistant"})
    if text is not None:
        data += event({"content": text})
    for index, call in enumerate(calls or []):
        arguments = call["function"]["arguments"]
        split = len(arguments) // 2
        data += event({"tool_calls": [{
            "index": index, "id": call["id"], "type": call["type"],
            "function": {"name": call["function"]["name"], "arguments": arguments[:split]},
        }]})
        data += event({"tool_calls": [{"index": index, "function": {"arguments": arguments[split:]}}]})
    data += event({}, "tool_calls" if calls else "stop")
    return io.BytesIO(data + b"data: [DONE]\n\n")


def named_call(call_id, name, **kwargs):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(kwargs)}}


def tool_call(call_id, url=None, **kwargs):
    if url is not None:
        kwargs["url"] = url
    return named_call(call_id, "extract_web_table", **kwargs)


DSML_CALL = (
    "<｜｜DSML｜｜ calls>\n"
    "<｜｜DSML｜｜ invoke name=\"run_cli\">\n"
    "<｜｜DSML｜｜ parameter name=\"action\" string=\"true\">list_directory</｜｜DSML｜｜ parameter>\n"
    "<｜｜DSML｜｜ parameter name=\"path\" string=\"true\">技能</｜｜DSML｜｜ parameter>\n"
    "</｜｜DSML｜｜ invoke>\n"
    "</｜｜DSML｜｜ calls>"
)


class ExecutionAgentTests(unittest.TestCase):
    @patch("chat_agent.provider.urlopen")
    def test_usage_only_stream_events_and_missing_usage(self, send):
        stats = []
        usage = {"prompt_tokens":42, "completion_tokens":5, "prompt_cache_hit_tokens":32}
        frame = b"data: " + json.dumps({"choices":[],"usage":usage}).encode() + b"\n\n"
        send.side_effect = [io.BytesIO(event({"content":"好"}, "stop")+frame+frame+b"data: [DONE]\n\n"), response("收到")]
        bot = ExecutionAgent("test-key")
        bot.reply("查询", on_stats=stats.append)
        self.assertEqual(stats[-1]["input_tokens"],42)
        self.assertEqual(stats[-1]["cache_input"],42)
        self.assertEqual(stats[-1]["measured"],1)
        bot.reply("下一步", on_stats=stats.append)
        self.assertEqual(stats[-1]["measured"],0)
        self.assertNotIn("prompt_cache_hit_tokens", str(send.call_args.args[0].data))

    def test_paper_cut_prompt_preserves_confirmed_choices_and_validates_counts(self):
        self.assertIn("历史记录是任务状态的一部分", SYSTEM_PROMPT)
        self.assertIn("已确认的决定不可重问", SYSTEM_PROMPT)
        self.assertIn("compRank", SYSTEM_PROMPT)
        self.assertIn("不要求它按 ACS/KD 任一单项单调排列", SYSTEM_PROMPT)
        self.assertIn("计划批人数之和必须等于剩余人数", SYSTEM_PROMPT)
        self.assertIn("若已确认末尾无声", SYSTEM_PROMPT)

    def setUp(self):
        prompt = patch("chat_agent.agent._system_prompt", return_value=SYSTEM_PROMPT)
        prompt.start()
        self.addCleanup(prompt.stop)

    @patch("chat_agent.provider.urlopen")
    def test_text_is_emitted_before_the_stream_finishes(self, send):
        chunks = []

        class LiveResponse(io.BytesIO):
            def __iter__(self):
                yield b": heartbeat\r\n\r\n"
                yield from io.BytesIO(event({"content": "你"}).replace(b"\n", b"\r\n"))
                self_outer.assertEqual(chunks, ["你"])
                yield from io.BytesIO(event({"content": "好！"}))
                self_outer.assertEqual(chunks, ["你", "好！"])
                yield from io.BytesIO(event({}, "stop") + b"data: [DONE]\n\n")

        self_outer = self
        send.return_value = LiveResponse()
        chat = ExecutionAgent("test-key")
        self.assertEqual(chat.reply("打个招呼。", on_chunk=chunks.append), "你好！")
        self.assertEqual(chunks, ["你", "好！"])
        self.assertEqual(send.call_args.args[0].get_header("Accept"), "text/event-stream")

    @patch("chat_agent.provider.urlopen")
    def test_incomplete_stream_does_not_save_partial_text(self, send):
        send.side_effect = [io.BytesIO(event({"content": "不完整"})), response("正常回复")]
        chat = ExecutionAgent("test-key")
        chunks = []
        with self.assertRaisesRegex(ChatError, "输出中断"):
            chat.reply("这个问题没完成。", on_chunk=chunks.append)
        self.assertEqual(chunks, ["不完整"])
        self.assertEqual(chat.reply("重试。"), "正常回复")
        self.assertEqual(json.loads(send.call_args.args[0].data)["messages"], [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "重试。"},
        ])

    @patch("chat_agent.tool_registry.extract_web_table")
    @patch("chat_agent.provider.urlopen")
    def test_interrupted_tool_stream_never_runs_the_tool(self, send, extract):
        call = dict(tool_call("call_1", "https://www.vlr.gg/event/stats/42"), index=0)
        send.return_value = io.BytesIO(event({"tool_calls": [call]}) + event({}, "tool_calls"))
        with self.assertRaisesRegex(ChatError, "输出中断"):
            ExecutionAgent("test-key").reply("提取表格。")
        extract.assert_not_called()

    @patch("chat_agent.provider.urlopen")
    def test_second_turn_sends_both_sides_of_history(self, send):
        send.side_effect = [response("你好，小林！"), response("你叫小林。")]
        agent = ExecutionAgent("test-key")

        self.assertEqual(agent.reply("我叫小林。"), "你好，小林！")
        self.assertEqual(agent.reply("我叫什么？"), "你叫小林。")

        request = send.call_args.args[0]
        self.assertEqual(request.full_url, API_URL)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(json.loads(request.data), {
            "model": DEFAULT_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "我叫小林。"},
                {"role": "assistant", "content": "你好，小林！"},
                {"role": "user", "content": "我叫什么？"},
            ],
            "tools": BASE_TOOLS,
            "tool_choice": "auto",
            "thinking": {"type": "disabled"},
            "stream": True,
            "stream_options": {"include_usage": True},
        })

    @patch("chat_agent.provider.urlopen")
    def test_reset_drops_history(self, send):
        send.side_effect = [response("旧回复"), response("新回复")]
        agent = ExecutionAgent("test-key")
        agent.reply("旧问题")
        agent.reset()
        agent.reply("新问题")

        messages = json.loads(send.call_args.args[0].data)["messages"]
        self.assertEqual(messages, [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "新问题"},
        ])

    @patch("chat_agent.provider.urlopen")
    def test_failed_requests_do_not_pollute_history(self, send):
        http_error = HTTPError(API_URL, 401, "Unauthorized", {}, io.BytesIO(b"private-response-body"))
        send.side_effect = [response("第一轮回复"), http_error, response(None), response("成功")]
        agent = ExecutionAgent("test-key")
        agent.reply("第一轮问题")
        with self.assertRaisesRegex(ChatError, "HTTP 401") as error:
            agent.reply("失败问题")
        self.assertNotIn("private-response-body", str(error.exception))
        with self.assertRaisesRegex(ChatError, "没有返回文本回复"):
            agent.reply("空回复的问题")

        agent.reply("重试问题")
        messages = json.loads(send.call_args.args[0].data)["messages"]
        self.assertEqual([message["content"] for message in messages[1:]], [
            "第一轮问题", "第一轮回复", "重试问题",
        ])

    @patch("chat_agent.tool_registry.extract_web_table")
    @patch("chat_agent.provider.urlopen")
    def test_model_selects_the_tool_and_receives_its_result(self, send, extract):
        url = "https://www.vlr.gg/event/stats/9000/a-different-event?min_rounds=12"
        call = tool_call("call_01", url)
        result = {"columns": ["Player", "ACS"], "rows": [["小林", "190"]], "row_count": 1}
        extract.return_value = result
        send.side_effect = [response(None, [call]), response("| Player | ACS |\n|---|---|\n| 小林 | 190 |"), response("小林。")]
        chat = ExecutionAgent("test-key")

        events = []
        self.assertIn("| 小林 | 190 |", chat.reply(f"请把 {url} 提取成表格。", on_tool=events.append))
        self.assertEqual([(item["phase"], item["verb"], item["target"]) for item in events],
                         [("start", "提取表格", url), ("end", "提取表格", url)])
        self.assertEqual([item["status"] for item in events], ["ok", "ok"])
        extract.assert_called_once_with(url=url)
        next_request = json.loads(send.call_args.args[0].data)
        self.assertEqual(next_request["messages"][-2], {"role": "assistant", "content": None, "tool_calls": [call]})
        tool_result = next_request["messages"][-1]
        self.assertEqual((tool_result["role"], tool_result["tool_call_id"]), ("tool", "call_01"))
        self.assertEqual(json.loads(tool_result["content"]), result)

        self.assertEqual(chat.reply("刚才是谁？"), "小林。")
        self.assertIn(tool_result, json.loads(send.call_args.args[0].data)["messages"])
        extract.assert_called_once()

    @patch("chat_agent.tool_registry.extract_web_table")
    @patch("chat_agent.provider.urlopen")
    def test_tool_error_is_returned_to_model_without_repeating_the_request(self, send, extract):
        url = "https://web.haojiao.cc/wiki/tour/game123/event456"
        extract.side_effect = TableError("该站点拒绝访问。")
        send.side_effect = [response(None, [tool_call("call_01", url), tool_call("call_02", url)]), response("该站点拒绝访问。")]

        self.assertEqual(ExecutionAgent("test-key").reply("整理赛事积分榜。"), "该站点拒绝访问。")
        extract.assert_called_once_with(url=url)
        tools = json.loads(send.call_args.args[0].data)["messages"][-2:]
        self.assertEqual([tool["tool_call_id"] for tool in tools], ["call_01", "call_02"])
        self.assertEqual(json.loads(tools[0]["content"]), {"error": "该站点拒绝访问。"})

    @patch("chat_agent.tool_registry.read_schedule", return_value={"source": "VLR.gg", "matches": []})
    @patch("chat_agent.tool_registry.read_haojiao_schedule", return_value={"unverified_dates": ["2026-12-07"]})
    @patch("chat_agent.tool_registry.web_search", return_value={"results": [{"url": "https://web.haojiao.cc/"}]})
    @patch("chat_agent.provider.urlopen")
    def test_rounds_can_search_read_haojiao_and_check_missing_schedule_days(self, send, search, read_calendar, schedule):
        send.side_effect = [
            response(None, [named_call("search", "web_search", query="号角 近期赛程")]),
            response(None, [named_call("calendar", "read_haojiao_schedule", days=5)]),
            response(None, [named_call("fallback", "read_schedule", days=5, start_on="2026-12-07")]),
            response("号角未核实 12 月 7 日；VLR.gg 此次没有返回当天比赛。"),
        ]
        result = ExecutionAgent("test-key").reply("去号角看看这几天的无畏契约比赛日程")
        self.assertIn("VLR.gg", result)
        search.assert_called_once_with(query="号角 近期赛程", api_key="test-key")
        read_calendar.assert_called_once_with(days=5, api_key="test-key")
        schedule.assert_called_once_with(days=5, start_on="2026-12-07", secret="test-key")

    @patch("chat_agent.tool_registry.run_paper_cut", return_value={"status": "denied"})
    def test_paper_cut_uses_the_existing_user_approval_callback(self, run_paper_cut):
        agent = ExecutionAgent("test-key")
        approve = lambda _: False
        result = agent._run_tool(named_call("demo", "run_paper_cut", action="demo"), {}, "构建剪纸样例", approve)
        self.assertEqual(result, {"status": "denied"})
        run_paper_cut.assert_called_once_with(action="demo", approve=approve, secret="test-key", root=agent.workspace)
        result = agent._run_tool(named_call("autoconfirm", "run_paper_cut", action="demo", approve=True), {}, "构建剪纸样例", approve)
        self.assertIn("error", result)
        run_paper_cut.assert_called_once()

    @patch("chat_agent.tool_registry.run_project_tests")
    @patch("chat_agent.tool_registry.edit_code")
    def test_development_approval_is_a_trusted_callback_never_a_tool_argument(self, edit_code, run_tests):
        agent = ExecutionAgent("test-key")
        approve = lambda _: False
        with self.subTest(tool="edit_code"):
            call = named_call("edit", "edit_code", path="tests/test_demo.py", new_text="pass", approve=True)
            self.assertIn("error", agent._run_tool(call, {}, "改文件", approve))
            edit_code.assert_not_called()
        with self.subTest(tool="run_project_tests"):
            call = named_call("tests", "run_project_tests", command="custom", approved=True)
            self.assertIn("error", agent._run_tool(call, {}, "跑测试", approve))
            run_tests.assert_not_called()
            agent._run_tool(named_call("tests-2", "run_project_tests"), {}, "跑测试", approve)
            run_tests.assert_called_once_with(approve=approve, secret="test-key", root=agent.workspace)

    @patch("chat_agent.tool_registry.extract_web_table", return_value={"source": "saved_html", "rows": [["小林"]]})
    @patch("chat_agent.provider.urlopen")
    def test_saved_html_requires_the_exact_path_in_the_current_user_message(self, send, extract):
        path = r"C:\赛事资料\第一 周\号角.html"
        user_input = f'"{path}"提取表格'
        send.side_effect = [
            response(None, [tool_call("call_01", html_file=path)]), response("请指定文件。"),
            response(None, [tool_call("call_02", html_file="号角.html"), tool_call("call_03", "https://www.haojiao.com/")]),
            response(None, [tool_call("call_04", html_file=path)]), response("本地表格已提取。"),
            response(None, [tool_call("call_05", html_file=path)]), response("请重新指定文件。"),
        ]
        agent = ExecutionAgent("test-key")
        self.assertEqual(agent.reply("提取表格。"), "请指定文件。")
        extract.assert_not_called()
        self.assertEqual(agent.reply(user_input), "本地表格已提取。")
        extract.assert_called_once_with(html_file=path)
        self.assertEqual(agent.reply("再读取一次。"), "请重新指定文件。")
        extract.assert_called_once()

    @patch("chat_agent.tool_registry.read_local_file")
    def test_file_tools_use_the_session_workspace_as_root(self, read_file):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            workspace = root / "project"
            workspace.mkdir()
            session = MemoryStore(root / "memory").create_session(title="工作区测试", workspace=str(workspace))
            agent = ExecutionAgent("test-key", session=session)
            self.assertEqual(agent.workspace, workspace.resolve())
            self.assertEqual(session.info()["workspace"], str(workspace.resolve()))
            agent._run_tool(named_call("read", "read_local_file", path="notes.md"), {}, "看看说明")
        read_file.assert_called_once_with(path="notes.md", root=workspace.resolve(), secret="test-key")
        self.assertEqual(ExecutionAgent("test-key").workspace, Path(__file__).resolve().parents[1])
        self.assertEqual(agent._edit_policy, "workspace")

    def test_workspace_must_be_an_absolute_directory_path(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            store = MemoryStore(Path(tmp) / "memory")
            with self.assertRaises(SessionError):
                store.create_session(workspace="relative/dir")
            with self.assertRaises(SessionError):
                store.create_session(title="两行\n标题")
            session = store.create_session()
            self.assertEqual(session.info()["workspace"], str(Path(__file__).resolve().parents[1]))

    @patch("chat_agent.agent.MAX_TOOL_CALLS", 2)
    def test_tool_budget_skips_extra_calls_but_keeps_the_turn_alive(self):
        agent = ExecutionAgent("test-key")
        notices = []
        calls = [named_call(f"read-{index}", "read_local_file", path=f"f{index}.txt") for index in range(3)]
        with patch.object(agent, "_completion", side_effect=[
            {"content": None, "tool_calls": calls},
            {"content": "先总结到这里。", "tool_calls": []},
        ]), patch.object(agent, "_run_tool", return_value={"ok": True}) as runner:
            answer = agent.reply("读三个文件", on_notice=notices.append)
        self.assertEqual(answer, "先总结到这里。")
        self.assertEqual(runner.call_count, 2)
        self.assertIn("额度", notices[0])
        logged = json.dumps(agent._messages, ensure_ascii=False)
        self.assertIn("没有执行", logged)

    def test_dsml_markup_is_parsed_into_calls_and_never_shown(self):
        calls, text = parse_dsml_calls("先看看目录。\n" + DSML_CALL)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "run_cli")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),
                         {"action": "list_directory", "path": "技能"})
        self.assertEqual(text, "先看看目录。")
        numeric = DSML_CALL.replace(
            "</｜｜DSML｜｜ invoke>", "<｜｜DSML｜｜ parameter name=\"limit\">5</｜｜DSML｜｜ parameter></｜｜DSML｜｜ invoke>")
        self.assertEqual(json.loads(parse_dsml_calls(numeric)[0][0]["function"]["arguments"])["limit"], 5)
        self.assertEqual(strip_dsml("答案<｜｜DSML｜｜ calls>\n</｜｜DSML｜｜ calls>"), "答案")
        self.assertNotIn("DSML", strip_dsml(DSML_CALL))

    @patch("chat_agent.tool_registry.run_cli", return_value={"entries": ["SKILL.md"]})
    def test_text_form_tool_call_is_executed_and_the_markup_is_hidden(self, run_cli):
        agent = ExecutionAgent("test-key")
        chunks = []
        with patch.object(agent, "_completion", side_effect=[
            {"content": DSML_CALL, "tool_calls": []},
            {"content": "目录已读取。", "tool_calls": []},
        ]):
            answer = agent.reply("看看技能目录", on_chunk=chunks.append)
        self.assertEqual(answer, "目录已读取。")
        self.assertNotIn("DSML", "".join(chunks))
        run_cli.assert_called_once_with(action="list_directory", path="技能", approve=None,
                                        secret="test-key", root=agent.workspace)

    def test_stream_filter_withholds_split_markup_but_keeps_plain_angle_brackets(self):
        stream = DsmlStreamFilter()
        pieces = ["<", "｜｜DS", "ML｜｜ calls>\n", "<｜｜DSML｜｜ invoke name=\"run_cli\">\n",
                  "</｜｜DSML｜｜ invoke>", "</｜｜DSML｜｜ calls>"]
        self.assertEqual("".join(stream.feed(piece) for piece in pieces) + stream.flush(), "")
        # 即使结束标签被拆成多个很短的片段，也应能正确识别。
        closing = "</｜｜DSML｜｜ calls>"
        chunks = [DSML_CALL[:-len(closing)], *list(closing)]
        self.assertEqual("".join(stream.feed(piece) for piece in chunks) + stream.flush(), "")
        plain = DsmlStreamFilter()
        self.assertEqual(plain.feed("3 < 4"), "3 ")
        self.assertEqual(plain.flush(), "< 4")


if __name__ == "__main__":
    unittest.main()
