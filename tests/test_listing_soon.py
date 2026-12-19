"""python3 -m unittest discover tests（scrape_ipos は playwright を読み込むので、無い環境では飛ばす）"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    import scrape_ipos as S  # noqa: E402
except ImportError:          # playwright が無い
    S = None


def co(events, reg=None, ns=None):
    return {"events": [{"filing_type": f, "event_date": d} for f, d in events], "exchange_reg_date": reg, "nasdaq_status": ns}


@unittest.skipIf(S is None, "playwright not installed")
class ListingSoon(unittest.TestCase):
    TODAY = "2026-12-12"

    def test_effect_or_8a_without_424b4(self):
        # LIS：12/11 に 8-A と EFFECT、上場は 12/16、424B4 は 12/17
        self.assertEqual(S.listing_soon_signal(co([("S-1/A", "2026-11-20"), ("EFFECT", "2026-12-11")], "2026-12-11"), self.TODAY), "2026-12-11")
        self.assertEqual(S.listing_soon_signal(co([("S-1/A", "2026-11-20")], "2026-12-10"), self.TODAY), "2026-12-10")

    def test_not_soon(self):
        self.assertIsNone(S.listing_soon_signal(co([("S-1/A", "2026-11-20")]), self.TODAY))                      # 目印なし
        self.assertIsNone(S.listing_soon_signal(co([("EFFECT", "2026-12-11"), ("424B4", "2026-12-12")]), self.TODAY))  # 価格決定済み
        self.assertIsNone(S.listing_soon_signal(co([("EFFECT", "2026-12-11"), ("RW", "2026-12-12")]), self.TODAY))     # 撤回
        self.assertIsNone(S.listing_soon_signal(co([("EFFECT", "2026-11-01")]), self.TODAY))                      # 14日より前
        self.assertIsNone(S.listing_soon_signal(co([("EFFECT", "2026-12-11")], ns="upcoming"), self.TODAY))       # 予定表にある
        self.assertIsNone(S.listing_soon_signal(co([("S-11/A", "2026-12-01"), ("EFFECT", "2026-12-11")]), self.TODAY))  # REIT
        self.assertIsNone(S.listing_soon_signal(co([("EFFECT", "2026-12-11"), ("424B1", "2026-12-11")]), self.TODAY))  # 424B1 で出す IPO
        self.assertIsNone(S.listing_soon_signal(co([("EFFECT", "2026-06-01"), ("EFFECT", "2026-12-11")]), self.TODAY))  # 2回目の EFFECT
        c = co([("EFFECT", "2026-12-11")]); c["sec_ticker"] = True
        self.assertIsNone(S.listing_soon_signal(c, self.TODAY))                                                    # もう取引されている

    def test_merge_marks_upcoming_without_a_date(self):
        sec = [{"cik": "1", "company_name": "LIS Technologies", "ticker": "LIS", "filing_type": "EFFECT", "filing_date": "2026-10-26",
                "events": [{"filing_type": "EFFECT", "event_date": S.datetime.now().strftime("%Y-%m-%d")}],
                "exchange_reg_date": None}]
        m = S.merge_all(sec, {"upcoming": [], "priced": [], "filed": [], "withdrawn": []})
        self.assertEqual((m[0]["status"], m[0]["listing_soon"], m[0].get("expected_date")), ("upcoming", 1, None))
        # 予定表に日付が出たら、普通の上場予定（目印は 0）
        m = S.merge_all(sec, {"upcoming": [{"ticker": "LIS", "company_name": "LIS Technologies", "expected_date": "2030-01-05"}],
                              "priced": [], "filed": [], "withdrawn": []})
        self.assertEqual((m[0]["status"], m[0]["listing_soon"], m[0]["expected_date"]), ("upcoming", 0, "2030-01-05"))


if __name__ == "__main__":
    unittest.main()
