"""python3 -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import s1_analysis as A  # noqa: E402


def ipo(events, status="amended"):
    return {"id": "X", "cik": "1", "status": status, "events": events}


def ev(acc, form, d):
    return {"filing_type": form, "sec_accession": acc, "event_date": d}


def newest(i):
    """scrape_ipos._s1_accession と同じ：events の先頭の届出書"""
    for e in i["events"]:
        if e["filing_type"] in A.S1_FORMS:
            return e["sec_accession"]


class Fallback(unittest.TestCase):
    def setUp(self):
        self.i = ipo([ev("a3", "F-1/A", "2026-10-01"), ev("x", "EFFECT", "2026-10-05"),
                      ev("a2", "F-1/A", "2026-09-01"), ev("a1", "F-1", "2026-08-01")])
        self.empty = {"v": A.SCHEMA_VERSION}

    def test_new_filing_is_analyzed_first(self):
        self.assertEqual(A._targets([self.i], {}, newest), [(self.i, "a3")])

    def test_empty_latest_falls_back_to_the_one_before(self):
        cache = {"a3": {"ipo_id": "X", "data": self.empty, "empty": True}}
        self.assertEqual(A._targets([self.i], cache, newest)[0][1], "a2")
        cache["a2"] = {"ipo_id": "X", "data": self.empty, "empty": True}
        self.assertEqual(A._targets([self.i], cache, newest)[0][1], "a1")

    def test_done_when_an_earlier_filing_had_content(self):
        cache = {"a3": {"ipo_id": "X", "data": self.empty, "empty": True},
                 "a2": {"ipo_id": "X", "data": {"v": A.SCHEMA_VERSION, "revenue": 1}, "empty": False}}
        self.assertEqual(A._targets([self.i], cache, newest), [])

    def test_bank_conversion_heading(self):
        t = "x\n**SELECTED FINANCIAL AND OTHER DATA** | | 45\n" + "y\n" * 50 + "\nSelected Financial and Other Data\nTotal assets 1,000\n"
        self.assertIn("Total assets", A.excerpt(t))


if __name__ == "__main__":
    unittest.main()
