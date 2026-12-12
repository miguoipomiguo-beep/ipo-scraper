import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import extras  # noqa: E402


class QuietNotices(unittest.TestCase):
    def setUp(self):
        extras._last_lockups = [
            {"deal_id": "1~2026-12-15", "ticker": "ANT", "company_name": "Anthropic", "quiet_period_date": "2026-12-13"},
            {"deal_id": "1", "ticker": "ANT", "company_name": "Anthropic", "quiet_period_date": "2026-12-13"},
            {"deal_id": "2", "ticker": "LATE", "company_name": "Late Co", "quiet_period_date": "2026-12-20"},
        ]

    def test_one_notice_per_company_the_day_before(self):
        state = {}
        out = extras.quiet_notices([{"ticker": "ANT", "id": "ipo-ant"}], state, today=date(2026, 12, 12))
        self.assertEqual([o["ipo_id"] for o in out], ["ipo-ant"])
        self.assertEqual(out[0]["type"], "quiet_period")
        for k in ("title_ja", "body_ko", "body_de"):
            self.assertTrue(out[0][k])

    def test_sent_only_once(self):
        state = {}
        extras.quiet_notices([{"ticker": "ANT", "id": "ipo-ant"}], state, today=date(2026, 12, 12))
        again = extras.quiet_notices([{"ticker": "ANT", "id": "ipo-ant"}], state, today=date(2026, 12, 12))
        self.assertEqual(again, [])

    def test_nothing_on_other_days(self):
        self.assertEqual(extras.quiet_notices([], {}, today=date(2026, 12, 10)), [])


if __name__ == "__main__":
    unittest.main()
