"""python3 -m unittest discover tests"""
import os
import sys
import unittest
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import calendar_alt as C  # noqa: E402
import extras  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


class Expected(unittest.TestCase):
    def test_three_forms(self):
        self.assertEqual(C.parse_expected("9/11/2025 Thursday"), ("day", date(2025, 9, 11)))
        self.assertEqual(C.parse_expected("9/15/2025 Week of"), ("week", date(2025, 9, 19)))   # 金曜日
        self.assertEqual(C.parse_expected("12/18/2026 Priced"), ("priced", date(2026, 12, 18)))
        self.assertEqual(C.parse_expected("TBA"), (None, None))


class Calendar(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(FIX, "iposcoop_calendar_20250910.html"), errors="ignore") as f:
            self.up, self.priced = C.parse_calendar(f.read())

    def test_upcoming_rows(self):
        self.assertEqual(len(self.up), 19)
        figr = next(i for i in self.up if i["ticker"] == "FIGR")
        self.assertEqual(figr["expected_date"], "2025-09-11")
        self.assertEqual(figr["price_range"], "20.0-22.0")
        self.assertEqual(figr["shares_offered"], 31_500_000)
        self.assertTrue(all(i["expected_date"] >= "2025-09-10" for i in self.up))

    def test_priced_row_uses_the_single_price(self):
        klar = next(i for i in self.priced if i["ticker"] == "KLAR")
        self.assertEqual((klar["actual_date"], klar["offer_price"]), ("2025-09-10", 40.0))

    def test_week_of_is_marked(self):
        figr = next(i for i in self.up if i["ticker"] == "FIGR")
        self.assertFalse(figr["expected_week"])
        self.assertTrue(any(i["expected_week"] for i in self.up))     # 「Week of」の行がある

    def test_short_rows_are_skipped(self):
        page = ("<table><tr>" + "".join(f"<th>{h}</th>" for h in C.CAL_HEADERS) + "</tr>"
                "<tr><td>Ad</td><td>x</td><td>x</td><td>x</td><td>x</td><td>x</td></tr>"
                "<tr><td>Real Co</td><td>REAL</td><td>GS</td><td>5.0</td><td>10.00</td><td>12.00</td><td>$ 55.0 mil</td><td>1/14/2027 Wednesday</td></tr></table>")
        up, _ = C.parse_calendar(page)
        self.assertEqual([i["ticker"] for i in up], ["REAL"])

    def test_layout_change_is_loud(self):
        with self.assertRaises(ValueError):
            C.parse_calendar("<table><tr><th>Name</th></tr></table>")


class Last12(unittest.TestCase):
    PAGE = ("<table><tr><th>Company</th><th>Symbol</th><th>Industry</th><th>Offer Date</th><th>Shares (millions)</th>"
            "<th>Offer Price</th><th>1st Day Close</th></tr>"
            "<tr><td>LIS Technologies</td><td>LIS</td><td>Tech</td><td>12/16/2026</td><td>3.1</td><td>$6.00</td><td>$7.03</td><td>x</td></tr>"
            "<tr><td>Old Co (Stock-Only SPAC)</td><td>OLD</td><td>Tech</td><td>11/01/2026</td><td>5.0</td><td>$10.00</td><td>$10</td><td>x</td></tr>"
            "<tr><td>Ancient</td><td>ANC</td><td>Tech</td><td>01/01/2026</td><td>5.0</td><td>$10.00</td><td>$10</td><td>x</td></tr></table>")

    def test_recent_only_and_rounded_shares_only_when_fresh(self):
        rows = C.parse_last12(self.PAGE, date(2026, 12, 19))
        self.assertEqual([r["ticker"] for r in rows], ["LIS", "OLD"])
        self.assertEqual(rows[0]["shares_offered"], 3_100_000)     # 3日前：使う
        self.assertIsNone(rows[1]["shares_offered"])               # 48日前：D1 の正確な値を残す
        self.assertEqual(rows[1]["company_name"], "Old Co")        # 括弧書きは外す


class FiledPriced(unittest.TestCase):
    PAGE = ("<table><tr><th>File Date</th><th>Company</th><th>Symbol</th><th>Managers</th><th>Shares(millions)</th>"
            "<th>PriceLow</th><th>PriceHigh</th><th>Est $ Vol(millions)</th><th>ExpectedTo Trade</th></tr>"
            "<tr><td>2026-12-15</td><td>Kartoon Studios Acquisition</td><td>KACQ U</td><td>x</td><td>11.50</td><td>$10.00</td>"
            "<td>$10.00</td><td>$115.00</td><td>Priced</td><td>S/O</td></tr>"
            "<tr><td>2026-06-01</td><td>Old Co</td><td>OLD</td><td>x</td><td>1</td><td>$5.00</td><td>$5.00</td><td>$5</td><td>Priced</td><td>S/O</td></tr>"
            "<tr><td>2026-12-15</td><td>Not Yet</td><td>NYET</td><td>x</td><td>1</td><td>$5.00</td><td>$7.00</td><td>$5</td><td>TBA</td><td>S/O</td></tr></table>")

    def test_recent_priced_only(self):
        rows = C.parse_filed_priced(self.PAGE, date(2026, 12, 19))
        self.assertEqual([(r["ticker"], r["offer_price"]) for r in rows], [("KACQU", 10.0)])


class Exchange(unittest.TestCase):
    def test_detail_page(self):
        page = '<div><span>Exchange</span></div><div><span>NASDAQ</span></div><span>Shares (millions):</span>'
        self.assertEqual(C.parse_exchange(page), "NASDAQ")
        self.assertIsNone(C.parse_exchange("<p>nothing</p>"))


class LockupFallback(unittest.TestCase):
    def test_rows_from_listing_date_and_s1_days(self):
        alt = [{"ticker": "LIS", "company_name": "LIS Technologies", "actual_date": "2026-12-16", "offer_price": 6.0},
               {"ticker": "NODAY", "company_name": "No Days Inc", "actual_date": "2026-12-16", "offer_price": 6.0},
               {"ticker": "LARSU", "company_name": "Laris Growth Acquisition Corp.", "actual_date": "2026-12-18", "offer_price": 10.0}]
        rows = extras._alt_lockup_rows(alt, {"LIS": 180, "LARSU": 180}.get, datetime(2026, 12, 19))
        self.assertEqual(list(rows), ["scoop:LIS:2026-12-16"])              # 日数が無い・SPAC は作らない
        r = rows["scoop:LIS:2026-12-16"]
        self.assertEqual((r["lockup_date"], r["quiet_period_date"]), ("2027-06-14", "2027-01-10"))


class LockupRecheck(unittest.TestCase):
    def test_change_words_near_lockup(self):
        t = "On December 1, the representatives agreed to waive the lock-up restrictions for 2,000,000 shares held by the CEO."
        self.assertIn("waive", extras.lockup_change_snippet(t))
        self.assertIn("early release", extras.lockup_change_snippet("The Company announced an early release of the lock-up for employees."))
        self.assertIsNone(extras.lockup_change_snippet("Our officers are subject to a 180-day lock-up period."))
        boiler = ("Morgan Stanley may, in their sole discretion, release all or any portion of the shares subject to "
                  "the lock-up agreements at any time.")
        self.assertIsNone(extras.lockup_change_snippet(boiler))
        self.assertIsNone(extras.lockup_change_snippet("Quarterly results released today."))


if __name__ == "__main__":
    unittest.main()
