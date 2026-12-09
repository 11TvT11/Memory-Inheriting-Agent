import json
import unittest

from chat_agent.tool_activity import MAX_ITEMS, collect, describe, summary


def call(name, call_id="call_1", **arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


class DescribeTests(unittest.TestCase):
    def test_known_tools_name_their_locator(self):
        item = describe(call("read_local_file", path="队伍/2026/晋升赛/DRG/Life.png"))
        self.assertEqual(item, {"name": "read_local_file", "verb": "读取文件",
                                "target": "队伍/2026/晋升赛/DRG/Life.png", "status": "ok", "detail": ""})

    def test_paper_cut_action_selects_the_verb(self):
        self.assertEqual(describe(call("run_paper_cut", action="preflight", brief="brief.json"))["verb"], "预检视频")
        self.assertEqual(describe(call("run_paper_cut", action="render", job_id="abc"))["verb"], "渲染视频")
        self.assertEqual(describe(call("run_paper_cut", action="status"))["verb"], "检查视频")

    def test_error_results_are_reported_with_a_capped_detail(self):
        item = describe(call("edit_code", path="brief.json"), {"error": "行" * 400})
        self.assertEqual(item["status"], "error")
        self.assertEqual(item["verb"], "修改文件")
        self.assertLessEqual(len(item["detail"]), 161)
        self.assertTrue(item["detail"].endswith("…"))

    def test_denied_tools_are_marked_skipped_not_failed(self):
        item = describe(call("run_paper_cut", action="preflight", brief="brief.json"),
                        {"action": "preflight", "status": "denied", "message": "未获得本次用户确认；没有执行。"})
        self.assertEqual(item["status"], "skipped")
        self.assertEqual(item["verb"], "预检视频")
        self.assertEqual(item["detail"], "未获得本次用户确认；没有执行。")

    def test_malformed_or_unknown_calls_degrade_instead_of_raising(self):
        self.assertEqual(describe({"function": {"name": "edit_code", "arguments": "{not json"}}),
                         {"name": "edit_code", "verb": "修改文件", "target": "", "status": "ok", "detail": ""})
        self.assertEqual(describe({"function": {"name": "made_up"}})["verb"], "调用工具")
        self.assertEqual(describe("not a call")["verb"], "调用工具")
        self.assertEqual(describe(None), {"name": "", "verb": "调用工具", "target": "",
                                          "status": "ok", "detail": ""})

    def test_targets_are_single_line_and_never_include_arguments_verbatim(self):
        long_path = "a/" * 200
        item = describe(call("read_local_file", path=long_path, start_line=7))
        self.assertLessEqual(len(item["target"]), 121)
        self.assertNotIn("\n", item["target"])
        self.assertNotIn("start_line", item["target"])


class SummaryTests(unittest.TestCase):
    def test_collapsed_line_lists_each_verb_once(self):
        items = [describe(call("read_local_file", path="a")), describe(call("read_local_file", path="b")),
                 describe(call("run_cli", path="."))]
        self.assertEqual(summary(items), "已读取文件，执行命令")

    def test_three_or_more_verbs_end_with_etc(self):
        items = [describe(call("read_local_file", path="a")), describe(call("edit_code", path="b")),
                 describe(call("run_cli", path="."))]
        self.assertEqual(summary(items), "已读取文件，修改文件，执行命令等")

    def test_empty_batches_have_no_line(self):
        self.assertEqual(summary([]), "")
        self.assertEqual(summary([{"verb": ""}]), "")


class CollectTests(unittest.TestCase):
    def test_saved_turns_keep_the_calls_but_not_the_results(self):
        messages = [
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": None, "tool_calls": [call("read_local_file", path="README.md")]},
            {"role": "tool", "tool_call_id": "call_1",
             "content": json.dumps({"text": "SECRET BODY", "path": "README.md"})},
            {"role": "assistant", "content": "回答"},
        ]
        items = collect(messages)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["target"], "README.md")
        self.assertNotIn("SECRET BODY", json.dumps(items, ensure_ascii=False))

    def test_failed_calls_keep_their_error_and_items_are_capped(self):
        calls = [call("read_local_file", call_id=f"call_{index}", path=f"{index}.md") for index in range(MAX_ITEMS + 5)]
        messages = [{"role": "assistant", "content": None, "tool_calls": calls},
                    {"role": "tool", "tool_call_id": "call_0", "content": json.dumps({"error": "找不到文件"})}]
        items = collect(messages)
        self.assertEqual(len(items), MAX_ITEMS)
        self.assertEqual(items[0]["status"], "error")
        self.assertEqual(items[0]["detail"], "找不到文件")

    def test_missing_results_and_odd_messages_are_ignored(self):
        self.assertEqual(collect([]), [])
        self.assertEqual(collect([{"role": "assistant", "content": "没有调用", "tool_calls": "bad"}]), [])
        items = collect([{"role": "assistant", "content": None, "tool_calls": [{"id": "x"}]}])
        self.assertEqual(items[0]["status"], "ok")
        self.assertEqual(items[0]["target"], "")


if __name__ == "__main__":
    unittest.main()
