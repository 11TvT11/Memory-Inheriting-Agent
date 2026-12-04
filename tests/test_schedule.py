import unittest
from datetime import datetime, timezone
from email.message import Message
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import URLError

from chat_agent import schedule
from chat_agent.safe_tools import ToolError


NOW = datetime(2026, 12, 3, 3, 56, tzinfo=timezone.utc)
SOURCE = "https://www.vlr.gg/matches"
REFERENCE = "/795961/qt-dig-vs-lft-vct-2027-pacific-kickoff-japan-qualifier-ubqf"
REFERENCE_URL = "https://www.vlr.gg" + REFERENCE
ICAL = "https://www.vlr.gg/event/ical/3210"
PAGE2 = SOURCE + "/?page=2"


def match(path=REFERENCE, clock="4:00 PM", status="Upcoming", teams=("QT DIG∞", "LFT"), event=None):
    return f'''<a href="{path}" class="wf-module-item match-item mod-color">
      <div class="match-item-time">{clock}</div>
      <div class="match-item-vs">
        <div class="match-item-vs-team"><div class="match-item-vs-team-name">
          <div class="text-of"><span class="flag mod-jp"></span>{teams[0]}</div></div>
          <div class="match-item-vs-team-score">&ndash;</div></div>
        <div class="match-item-vs-team"><div class="match-item-vs-team-name">
          <div class="text-of">{teams[1]}</div></div></div>
      </div><div class="match-item-eta"><div class="ml-status">{status}</div></div>
      <div class="match-item-event text-of"><div class="match-item-event-series text-of">
         Playoffs&ndash;Upper Quarterfinals</div>{event or 'VCT 2027: Pacific Kickoff - Japan Qualifier'}</div>
    </a>'''


def group(day, *rows, today=False):
    marker = '<span class="wf-tag">Today</span>' if today else ""
    return f'<div class="wf-label mod-large">{day} {marker}</div><div class="wf-card">{"".join(rows)}</div>'


def page(*groups, next_page=None):
    link = f'<link rel="next" href="{next_page}">' if next_page else ""
    return f'''<!DOCTYPE html><html><head>
      <meta property="og:title" content="Valorant esports Match Schedule | VLR.gg">{link}
      </head><body><a class="zx-tab is-active" href="/matches">Schedule</a>
      {"".join(groups)}</body></html>'''


def detail(clock="4:00 PM JST"):
    return f'''<!DOCTYPE html><html><body>
      <a href="/event/3210/vct-2027-pacific-kickoff-japan-qualifier/playoffs" class="match-header-event">VCT</a>
      <div class="match-header-date">
        <div class="moment-tz-convert" data-utc-ts="2026-12-03 02:00:00"
           data-moment-format="dddd, MMMM D">Thursday, December 3</div>
        <div class="moment-tz-convert" data-utc-ts="2026-12-03 02:00:00"
           data-moment-format="h:mm A z">{clock}</div>
      </div></body></html>'''


def calendar(utc="20261203T070000Z"):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "URL:https://www.vlr.gg/795962/another-match\r\nDTSTART:20261203T100000Z\r\nEND:VEVENT\r\n"
            f"BEGIN:VEVENT\r\nURL:{REFERENCE_URL[:68]}\r\n {REFERENCE_URL[68:]}\r\n"
            f"DTSTART:{utc}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        clock = patch.object(schedule, "_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def run_source(self, first, second=None, *, match_detail=None, ics=None, **kwargs):
        fixtures = {SOURCE: first, PAGE2: second, REFERENCE_URL: match_detail or detail(), ICAL: ics or calendar()}

        def fetch(_, url, mime="text/html"):
            self.assertEqual(mime, "text/calendar" if url == ICAL else "text/html")
            if fixtures[url] is None:
                raise ToolError("unavailable")
            return fixtures[url]

        with patch.object(schedule, "_fetch", side_effect=fetch) as loader:
            result = schedule.read_schedule(**kwargs)
        return result, [call.args[1] for call in loader.call_args_list]

    def test_verifies_calendar_and_includes_previous_day_after_conversion(self):
        first = page(group("Thu, December 3, 2026", match(), today=True), next_page="/matches/?page=2")
        second = page(group("Fri, December 4, 2026",
                            match("/795817/team-a-vs-team-b", "12:30 AM", teams=("A &amp; B", "TBD")),
                            match("/795818/team-c-vs-team-d", "1:00 AM")))
        result, requests = self.run_source(first, second, days=1)
        self.assertEqual(requests, [SOURCE, REFERENCE_URL, ICAL, PAGE2])
        self.assertEqual(result["source_url"], SOURCE)
        self.assertEqual(result["window"], {"start": "2026-12-03", "end_inclusive": "2026-12-03"})
        self.assertEqual(result["source_timezone"], "JST")
        self.assertEqual(result["source_utc_offset_minutes"], 540)
        self.assertEqual(result["timezone"], "Asia/Shanghai (UTC+08:00)")
        self.assertEqual(result["timezone_evidence"], {"match_url": REFERENCE_URL, "calendar_url": ICAL})
        self.assertEqual(result["checked_at"], "2026-12-03T03:56:00+00:00")
        self.assertEqual([m["start"] for m in result["matches"]], ["2026-12-03T15:00+08:00", "2026-12-03T23:30+08:00"])
        self.assertEqual(result["matches"][0]["teams"], ["QT DIG∞", "LFT"])
        self.assertEqual(result["matches"][0]["stage"], "Playoffs–Upper Quarterfinals")
        self.assertEqual(result["matches"][1]["teams"], ["A & B", "TBD"])
        self.assertFalse(result["partial"])

    def test_start_on_keeps_only_the_missing_calendar_days(self):
        first = page(group("Thu, December 3, 2026", match(), today=True),
                     group("Fri, December 4, 2026", match("/795818/upcoming-match")))
        result, _ = self.run_source(first, days=2, start_on="2026-12-04")
        self.assertEqual(result["window"], {"start": "2026-12-04", "end_inclusive": "2026-12-04"})
        self.assertEqual([m["start"] for m in result["matches"]], ["2026-12-04T15:00+08:00"])
        with self.assertRaises(ToolError):
            self.run_source(first, days=2, start_on="2026-12-05")

    def test_cst_abbreviation_requires_calendar_to_verify_offset(self):
        first = page(group("Thu, December 3, 2026", match(clock="3:00 PM"), today=True))
        result, _ = self.run_source(first, match_detail=detail("3:00 PM CST"))
        self.assertEqual(result["source_utc_offset_minutes"], 480)
        self.assertEqual(result["matches"][0]["start"], "2026-12-03T15:00+08:00")
        result, _ = self.run_source(first, match_detail=detail("3:00 PM CST"), ics=calendar("20261203T210000Z"))
        self.assertIsNone(result["source_timezone"])
        self.assertEqual(result["matches"][0]["start"], "2026-12-03T15:00")

    def test_unverified_uses_site_today_only_and_preserves_raw_time_label(self):
        first = page(group("Thu, December 3, 2026", match(), today=True))
        result, requests = self.run_source(first, match_detail=detail("4:00 PM EST"))
        self.assertEqual(requests, [SOURCE, REFERENCE_URL])
        self.assertIsNone(result["source_timezone"])
        self.assertIn("unverified", result["timezone"])
        self.assertEqual(result["matches"][0]["start"], "2026-12-03T16:00")
        self.assertTrue(result["partial"])
        result, _ = self.run_source(page(group("Thu, December 3, 2026", match())), match_detail=detail("4:00 PM EST"))
        self.assertIsNone(result["window"])
        self.assertEqual(result["matches"], [])
        self.assertTrue(result["partial"])

    def test_bad_pagination_and_missing_subsequent_page_are_partial(self):
        group1 = group("Thu, December 3, 2026", match(), today=True)
        first = page(group1, next_page="https://example.invalid/elsewhere")
        result, requests = self.run_source(first)
        self.assertTrue(result["partial"])
        self.assertEqual(requests, [SOURCE, REFERENCE_URL, ICAL])
        first = page(group1, next_page="/matches/?page=2")
        result, requests = self.run_source(first)
        self.assertTrue(result["partial"])
        self.assertEqual(result["pages"], [SOURCE])
        self.assertEqual(requests[-1], PAGE2)

    def test_skips_bad_links_and_completed_rows_redacts_and_caps(self):
        first = page(group("Thu, December 3, 2026", match(),
                           match("/101/placeholder", "3:00 AM", teams=("TBD", "TBD")),
                           match("/102/live-match", "1:00 PM", status="Live",
                                 teams=("Red\u202e &amp; a-key-123456", "Blue")),
                           match("/103/finished", "1:00 PM", status="Completed"),
                           match("//example.invalid/104/bad-link"), today=True))
        with patch.object(schedule, "MAX_ROWS", 2):
            result, requests = self.run_source(first, secret="a-key-123456")
        self.assertEqual(len(requests), 3)
        self.assertTrue(result["partial"])
        self.assertEqual(result["matched_count"], 3)
        self.assertEqual(result["matches"][0]["teams"], ["Red & [已隐藏凭据]", "Blue"])
        self.assertEqual(result["matches"][0]["status"], "live")
        self.assertEqual(result["matches"][1]["url"], REFERENCE_URL)

    def test_no_matches_does_not_claim_complete_coverage(self):
        first = page(group("Thu, December 3, 2026", match()))
        with patch.object(schedule, "_now", return_value=datetime(2026, 12, 1, 17, tzinfo=timezone.utc)):
            result, _ = self.run_source(first, days=1)
        self.assertEqual(result["window"], {"start": "2026-12-02", "end_inclusive": "2026-12-02"})
        self.assertEqual(result["matches"], [])
        self.assertTrue(any("不代表没有比赛" in note for note in result["limitations"]))

    def test_layout_drift_invalid_argument_and_fetch_fail_closed(self):
        for days in (0, 8, True, 1.0, "5", None):
            with self.subTest(days=days), patch.object(schedule, "_fetch") as fetch:
                with self.assertRaises(ToolError):
                    schedule.read_schedule(days)
                fetch.assert_not_called()
        for body in ("<html><body>blocked</body></html>", page(), page(group("date missing", match()))):
            with self.subTest(body=body), self.assertRaises(ToolError):
                self.run_source(body)
        opener = Mock()
        opener.open.side_effect = URLError("not for tool output")
        with self.assertRaisesRegex(ToolError, "无法读取 VLR.gg"):
            schedule._fetch(opener, SOURCE)
        self.assertIsNone(schedule._NoRedirect().redirect_request(None, None, 302, None, {}, "http://localhost/"))

    def test_fetch_bounds_body_and_sends_no_secret_or_user_input(self):
        class Response(BytesIO):
            status = 200
            headers = Message()

        Response.headers["Content-Type"] = "text/html; charset=utf-8"
        opener = Mock()
        opener.open.return_value = Response(b"x" * 11)
        with patch.object(schedule, "MAX_BYTES", 10), self.assertRaisesRegex(ToolError, "超过读取上限"):
            schedule._fetch(opener, SOURCE)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, SOURCE)
        self.assertEqual(request.get_method(), "GET")
        self.assertFalse(request.has_header("Authorization"))
