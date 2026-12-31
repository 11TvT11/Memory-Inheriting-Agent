import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.table_tools import TableError, extract_web_table
from chat_agent.table_tools.calculations import compact_table, statistics
from chat_agent.table_tools.haojiao import parse_players, parse_standings, read_tournament


VLR_HTML = """
<table id="st-table">
<thead><tr><th>Player</th><th>Agent</th><th>R</th><th>K<sup>MAX</sup></th><th>ACS</th></tr></thead>
<tbody>
<tr><td><div class="st-pl-name">Scout</div><div class="st-pl-country">ABC</div></td>
<td><span class="st-agent"><img src="/img/vlr/game/agents/jett.png"><span class="st-agent-n">81%</span></span>
<div class="st-agent-more">+1</div></td><td>1.22</td><td>35</td><td>234</td></tr>
<tr><td><div class="st-pl-name">=1+1</div><div class="st-pl-country">NOP</div></td>
<td></td><td>-1.04</td><td>22</td><td>180</td></tr>
</tbody></table>
"""


class TableToolTests(unittest.TestCase):
    @patch("chat_agent.table_tools._read_html", return_value=VLR_HTML)
    def test_workspace_export_rejects_redirect(self, fetch):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            (root/"exports").mkdir()
            # 模拟 Windows 联接点，不需要系统创建链接的权限。
            with patch.object(Path,"lstat",return_value=SimpleNamespace(st_mode=0o40755,st_file_attributes=0x400)):
                with self.assertRaises(TableError):
                    extract_web_table("https://www.vlr.gg/event/stats/9000",workspace=root)
            self.assertFalse(list((root/"exports").iterdir()))


    @patch("chat_agent.table_tools._read_html", return_value=VLR_HTML)
    def test_calculation_uses_full_table_before_preview(self, fetch):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp, patch("chat_agent.table_tools.PROJECT_ROOT", Path(tmp)):
            result = extract_web_table("https://www.vlr.gg/event/stats/9000", preview_rows=1, task="ACS 合计")
        self.assertTrue(result["preview_truncated"])
        stats, = result["full_table_stats"]
        self.assertEqual((stats["sum"], stats["top_gap"], stats["count"]), ("414", "54", 2))
        self.assertEqual(stats["top_two"][1]["cells"]["Player"], "=1+1")
        self.assertIs(compact_table(result), result)

    def test_filter_decimal_and_invalid_data(self):
        rows = [["甲","有效","-0.3"], ["乙","有效","0.1"], ["丙","取消","4"]]
        cols = ["姓名","状态","成绩"]
        total, valid = statistics(cols, rows, "状态有效的最高成绩和分差")
        self.assertEqual(total["sum"], "3.8")
        self.assertEqual(valid["where"], {"状态":"有效"})
        self.assertEqual((valid["top_gap"],valid["sum"]), ("0.4","-0.2"))
        self.assertEqual(valid["top_two"][0]["row_number"], 2)
        for bad in (["丁","有效","NaN"], ["戊"], ["甲","有效",True]):
            self.assertFalse(statistics(cols, rows+[bad], "成绩合计"))
        data = dict(columns=["姓名","成绩"],rows=[["甲",1],["甲",True]],preview_truncated=False,row_count=2)
        reduced = compact_table(data)
        self.assertEqual(reduced["constant_columns"], {"姓名":"甲"})
        self.assertIs(reduced["rows"][1][0], True)
        self.assertEqual(data["columns"], ["姓名","成绩"])

    @patch("chat_agent.table_tools._read_html", return_value=VLR_HTML)
    def test_extracts_data_for_the_requested_url_and_writes_full_csv(self, fetch):
        url = "https://www.vlr.gg/event/stats/9000/another-event?sort=acs"
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            with patch("chat_agent.table_tools.PROJECT_ROOT", Path(tmp)):
                result = extract_web_table(url, preview_rows=1)
            target = Path(tmp) / result["csv_path"]
            with target.open(newline="", encoding="utf-8-sig") as file:
                rows = list(csv.reader(file))

        fetch.assert_called_once_with(url)
        self.assertEqual(result["columns"], ["Player", "Team", "Agent", "R", "KMAX", "ACS"])
        self.assertEqual(result["rows"], [["Scout", "ABC", "jett 81%; +1", "1.22", "35", "234"]])
        self.assertEqual(result["row_count"], 2)
        self.assertTrue(result["preview_truncated"])
        self.assertEqual(rows[2], ["'=1+1", "NOP", "", "-1.04", "22", "180"])

    @patch("chat_agent.table_tools._read_html", return_value='<div id="root"></div>')
    @patch("chat_agent.table_tools.haojiao.read_tournament", return_value=("standings", ["队伍", "场次"], [["队一", "2-1"]]))
    def test_passes_dynamic_haojiao_url_and_section(self, browser, fetch):
        url = "https://web.haojiao.cc/wiki/tour/otherGame/otherEvent"
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            with patch("chat_agent.table_tools.PROJECT_ROOT", Path(tmp)):
                result = extract_web_table(url, section="standings")
        fetch.assert_called_once_with(url)
        browser.assert_called_once_with(url, "standings")
        self.assertEqual(result["source"], "browser")
        self.assertEqual(result["rows"], [["队一", "2-1"]])
        self.assertTrue(result["csv_path"].startswith("exports/haojiao-otherEvent-standings-"))

    @patch("chat_agent.table_tools.haojiao.read_tournament")
    @patch("chat_agent.table_tools._read_html")
    def test_http_or_saved_html_can_supply_haojiao_rows_without_browser(self, fetch, browser):
        url = "https://web.haojiao.cc/wiki/tour/otherGame/otherEvent"
        html = """<div id="tour_detail_page"><table><thead><tr><th>选手</th><th>ACS</th></tr></thead>
        <tbody><tr><td>小林</td><td>219</td></tr></tbody></table></div>"""
        fetch.return_value = html
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            with patch("chat_agent.table_tools.PROJECT_ROOT", root):
                direct = extract_web_table(url, section="players")
                self.assertEqual(direct["source"], "http_html")
                self.assertEqual(direct["rows"], [["小林", "219"]])
                fetch.assert_called_once_with(url)
                fetch.reset_mock()
                imports = root / "imports"
                imports.mkdir()
                (imports / "号角.html").write_text(html, encoding="utf-8-sig")
                saved = extract_web_table(section="players", html_file="号角.html")
                self.assertEqual(saved["source"], "saved_html")
                self.assertIsNone(saved["source_url"])
                self.assertEqual(saved["rows"], direct["rows"])
                with self.assertRaisesRegex(TableError, "未能从本地 HTML 解析所请求的表格"):
                    extract_web_table(section="standings", html_file="号角.html")
                for filename in ("../other.html", "folder/other.html", ".env"):
                    with self.subTest(filename=filename), self.assertRaises(TableError):
                        extract_web_table(html_file=filename)
                with self.assertRaisesRegex(TableError, "任选其一"):
                    extract_web_table(url, html_file="号角.html")
        fetch.assert_not_called()
        browser.assert_not_called()

    @patch("chat_agent.table_tools.haojiao.read_tournament")
    @patch("chat_agent.table_tools._read_html")
    def test_browser_saved_file_at_unicode_absolute_path(self, fetch, browser):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            outside_imports = root / "第一 周"
            outside_imports.mkdir()
            path = outside_imports / "赛事数据 VLR.gg.html"
            saved_html = (
                VLR_HTML.replace('<th>Player</th><th>Agent</th>', '<th class="mod-player">Player</th><th data-col="agents">Agents</th>')
                .replace('/img/vlr/game/agents/jett.png', './赛事数据 VLR.gg_files/jett.png')
                .replace('id="st-table"', 'id="st-table" class="st-table mod-hide-maps"')
            )
            path.write_text(
                '<!-- saved from url=(0049)https://www.vlr.gg/event/stats/42/event?private=skip -->' + saved_html,
                encoding="utf-8",
            )
            with patch("chat_agent.table_tools.PROJECT_ROOT", root):
                result = extract_web_table(html_file=str(path))
            self.assertEqual(result["source"], "saved_html")
            self.assertEqual(result["source_url"], "https://www.vlr.gg/event/stats/42/event")
            self.assertEqual(result["row_count"], 2)
            self.assertEqual(result["columns"], ["Player", "Team", "Agent", "R", "KMAX", "ACS"])
            self.assertEqual(result["rows"][0], ["Scout", "ABC", "jett 81%; +1", "1.22", "35", "234"])
            self.assertTrue((root / result["csv_path"]).is_file())
        fetch.assert_not_called()
        browser.assert_not_called()

    @patch("chat_agent.table_tools._read_html", return_value='<div id="root"></div>')
    @patch("chat_agent.table_tools.haojiao.read_tournament", side_effect=TableError("无法启动 Edge。"))
    def test_dynamic_shell_and_browser_failure_are_reported_together(self, browser, fetch):
        with self.assertRaisesRegex(TableError, "源码不含.*无法启动 Edge.*本地文件路径"):
            extract_web_table("https://web.haojiao.cc/wiki/tour/otherGame/otherEvent")

    @patch("chat_agent.table_tools._read_html")
    def test_rejects_unsupported_targets_and_bad_arguments_before_network(self, fetch):
        for url in (
            "http://www.vlr.gg/event/stats/1",
            "https://www.vlr.gg.example.org/event/stats/1",
            "https://www.vlr.gg@127.0.0.1/event/stats/1",
            "https://www.vlr.gg/event/stats/../profile",
            "file:///C:/Windows",
        ):
            with self.subTest(url=url), self.assertRaises(TableError):
                extract_web_table(url)
        with self.assertRaises(TableError):
            extract_web_table("https://www.vlr.gg/event/stats/1", preview_rows=True)
        fetch.assert_not_called()

    @patch("playwright.sync_api.sync_playwright", side_effect=PermissionError("browser startup denied"))
    def test_browser_permission_failure_is_a_tool_error(self, start):
        with self.assertRaisesRegex(TableError, "无法启动 Edge"):
            read_tournament("https://web.haojiao.cc/wiki/tour/otherGame/otherEvent", "players")
        start.assert_called_once_with()

    def test_reads_rendered_haojiao_player_table(self):
        html = """
        <main id="tour_detail_page"><div class="ant-table">
        <table><thead><tr><th>排名</th><th>选手</th><th>特工</th><th>ACS</th>
        <th class="ant-table-cell-scrollbar"></th></tr></thead></table>
        <table><tbody><tr class="ant-table-measure-row"><td></td></tr>
        <tr><td>1</td><td>小林</td><td><img src="/jett.png" alt="捷风"></td><td>219</td></tr></tbody></table>
        </div></main>
        """
        self.assertEqual(parse_players(html), (["排名", "选手", "特工", "ACS"], [["1", "小林", "捷风", "219"]]))

    def test_reads_div_based_haojiao_standings(self):
        html = """
        <div id="tour_detail_page">
        <div class="_3nJ9C"><div class="_2LZdT"><span>队伍</span><span>场次</span></div>
        <div><div class="_1rjkV"><div class="srZSa">队一</div><div class="srZSa">2-0</div></div></div>
        </div></div>
        """
        self.assertEqual(parse_standings(html), (["队伍", "场次"], [["队一", "2-0"]]))
