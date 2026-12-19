"""python3 -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import similar_us as S  # noqa: E402


def row(i, d, ret, mcap=1e9, sector="software_internet", rev=0.0):
    return {"id": f"h{i}", "t": f"T{i}", "n": f"Co {i}", "d": d, "o": 10.0, "c": 10 + ret / 10, "r": ret,
            "f": {"revision": rev, "mcap": mcap, "deal": mcap / 10, "sector": sector, "float": 10.0, "secondary": 0.0,
                  "lockup": 180, "exchange": "Nasdaq", "foreign": False}}


class Scores(unittest.TestCase):
    def test_scales(self):
        self.assertEqual(S.s_ratio(100, 100), 10)
        self.assertEqual(S.s_ratio(100, 200), 7)
        self.assertEqual(S.s_ratio(100, 1000), 1)
        self.assertIsNone(S.s_ratio(None, 5))
        self.assertEqual(S.s_diff(0, 25, 25), 1)

    def test_missing_counts_as_four(self):
        a = dict(row(0, "2020-01-01", 0)["f"])
        b = {k: None for k in a}
        s, items = S.compare(a, b)
        self.assertEqual(s, S.MISSING)
        self.assertEqual(len(items), len(S.ITEMS))


class Block(unittest.TestCase):
    def setUp(self):
        self.hist = [row(i, f"2020-01-{i + 1:02d}", ret=i) for i in range(20)]
        self.hist.append(row(99, "2025-06-01", ret=500))      # 未来の会社

    def test_uses_only_the_past(self):
        b = S.similar_block(row(0, "", 0)["f"], "2021-01-01", self.hist)
        self.assertEqual(b["count"], 10)
        self.assertNotIn("T99", [t["ticker"] for t in b["top"]])
        self.assertEqual(len(b["top"]), 3)
        self.assertIsNone(S.similar_block(row(0, "", 0)["f"], "2020-01-05", self.hist))   # 過去が 10 社未満

    def test_same_ticker_is_excluded(self):
        h = self.hist + [row(50, "2020-12-30", ret=0)]
        h[-1]["t"] = "SAME"
        b = S.similar_block(h[-1]["f"], "2021-01-01", h, exclude_ticker="SAME")
        self.assertNotIn("SAME", [t["ticker"] for t in b["top"]])

    def test_revision_dominates(self):
        hist = [row(i, f"2020-01-{i + 1:02d}", ret=50, rev=20.0) for i in range(10)]
        hist += [row(i + 10, f"2020-02-{i + 1:02d}", ret=-5, rev=-15.0) for i in range(10)]
        b = S.similar_block(dict(hist[0]["f"], revision=-15.0), "2021-01-01", hist)
        self.assertEqual(b["median10"], -5)


class Parsing(unittest.TestCase):
    def test_range(self):
        t = "the initial public offering price per share will be between $14.00 and $16.00. We have applied"
        self.assertEqual(S.find_range(t), (14.0, 16.0))
        self.assertEqual(S.find_range("We expect that the initial public offering price will be $10.00 per share"), (10.0, 10.0))

    def test_offering_section_skips_table_of_contents(self):
        t = "TABLE OF CONTENTS The Offering 12 Risk Factors 15 " + "x " * 5000 + \
            "THE OFFERING Class A common stock offered 10,000,000 shares Class A common stock to be outstanding after this offering 50,000,000 shares"
        s = S.offering_section(t)
        self.assertTrue(s.startswith("THE OFFERING Class A"))

    def test_sector_and_exchange(self):
        self.assertEqual(S.sector_of("7372"), "software_internet")
        self.assertEqual(S.sector_of("6798"), "reit")
        self.assertIsNone(S.sector_of(None))
        self.assertEqual(S.exch("NASDAQ Global Select"), "Nasdaq")
        self.assertEqual(S.exch("NYSE MKT"), "NYSE")

    def test_spac_and_fund_are_skipped(self):
        self.assertFalse(S.is_operating({"company_name": "Oceanhawk Acquisition II Corp.", "industry": ""}))
        self.assertFalse(S.is_operating({"company_name": "X", "industry": "Financial Services – Special Purpose Acquisition Company"}))
        self.assertTrue(S.is_operating({"company_name": "Reddit, Inc.", "industry": "Internet"}))

    def test_scoop_rows_and_first_day_guards(self):
        page = ("<table><tr><td>Reddit</td><td>RDDT</td><td>MS</td><td>3/21/2024</td><td>22</td><td>$34.00</td>"
                "<td>$50.44</td><td>48%</td></tr></table>")
        rows = S.parse_scoop(page)
        self.assertEqual(rows[0]["ticker"], "RDDT")
        ipo = {"ticker": "RDDT", "actual_date": "2024-03-21", "offer_price": 34.0}
        self.assertAlmostEqual(S.first_day_for(ipo, rows)["ret"], 48.35, places=2)
        self.assertIsNone(S.first_day_for(dict(ipo, offer_price=30.0), rows))      # 公開価格が合わない
        self.assertIsNone(S.first_day_for(dict(ipo, actual_date="2024-04-10"), rows))  # 日付が離れている


if __name__ == "__main__":
    unittest.main()
