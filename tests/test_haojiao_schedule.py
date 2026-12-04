import unittest
from datetime import date
from unittest.mock import patch

from chat_agent.haojiao_schedule import HOME, read_haojiao_schedule
from chat_agent.safe_tools import ToolError


def fixture_match(time, a, b, event='Example Cup'):
    return f'{time}倒计时2:00:00\n\n(BO3)\n\n{a}\n\nVS\n\n{b}\n\n未开始\n\n{event}\n\n'


class HaojiaoScheduleTests(unittest.TestCase):
    @patch('chat_agent.haojiao_schedule._today', return_value=date(2026, 12, 3))
    @patch('chat_agent.haojiao_schedule.fetch_public_markdown')
    def test_finds_actual_date_sections_not_stale_text_or_finished_matches(self, fetch, today):
        content = '菜单\n' + '无关\n' * 3000 + '比赛日历\n\n'
        content += '2026.12.02星期三\n\n' + fixture_match('15:00', 'Old', 'Stale')
        content += '2026.12.03今天\n\n01:00已结束\n\n(BO3)\n\nFinished\n\n02\n\nOld\n\n'
        content += fixture_match('16:00', 'FPX', 'WLH')
        content += '2026.12.04星期五\n\n' + fixture_match('17:30', 'Team A', '待定')
        content += '到底了，本周暂无更多比赛\n\n2026.12.05星期六\n\n' + fixture_match('18:00', 'Post', 'Unrelated')
        fetch.return_value = ('号角', content)
        result = read_haojiao_schedule('test-key', 3)
        fetch.assert_called_once_with('test-key', HOME)
        self.assertEqual(result['covered_dates'], ['2026-12-03', '2026-12-04'])
        self.assertEqual(result['unverified_dates'], ['2026-12-05'])
        self.assertEqual([(match['time'], match['teams']) for match in result['matches']], [
            ('16:00', ['FPX', 'WLH']), ('17:30', ['Team A', '待定'])])
        self.assertIn('未明确标注', result['timezone'])
        self.assertTrue(result['partial'])

    @patch('chat_agent.haojiao_schedule.fetch_public_markdown', return_value=('号角', '网页外壳'))
    def test_missing_calendar_is_not_claimed_as_no_matches(self, fetch):
        with self.assertRaisesRegex(ToolError, '无法核实'):
            read_haojiao_schedule('test-key')
