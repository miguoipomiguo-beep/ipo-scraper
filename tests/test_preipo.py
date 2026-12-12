import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import preipo  # noqa: E402


class Normalize(unittest.TestCase):
    # The app (PreIPOWatch.normalize) is tested against these same pairs.
    CASES = [
        ("OpenAI Group PBC", "openai"),
        ("Stripe, Inc.", "stripe"),
        ("The Boring Company", "boring"),
        ("Johnson & Johnson", "johnson and johnson"),
        ("SPACE EXPLORATION TECHNOLOGIES CORP", "space exploration technologies"),
        ("Databricks Inc", "databricks"),
        ("  x.AI Holdings Corp ", "x ai"),
    ]

    def test_shared_cases(self):
        for raw, want in self.CASES:
            self.assertEqual(preipo.normalize(raw), want, raw)

    def test_watch_keys(self):
        self.assertEqual(preipo.watch_keys({"cik": "0001234567", "company_name": "Example AI, Inc."}),
                         ["cik:0001234567", "name:example ai"])
        self.assertEqual(preipo.watch_keys({"cik": None, "company_name": "Inc."}), [])


class NewFilings(unittest.TestCase):
    def test_first_run_is_silent(self):
        state = {}
        self.assertEqual(preipo.new_filings([{"id": "a", "status": "filed"}], state), [])
        self.assertTrue(state["initialized"])

    def test_only_unseen_active_filings(self):
        state = {"initialized": True, "seen": ["a"]}
        ipos = [{"id": "a", "status": "filed"}, {"id": "b", "status": "filed"},
                {"id": "c", "status": "withdrawn"}, {"id": "d", "status": "listed"}]
        self.assertEqual([i["id"] for i in preipo.new_filings(ipos, state)], ["b"])
        self.assertEqual(preipo.new_filings(ipos, state), [])


class Catalog(unittest.TestCase):
    CAT = [{"id": "example-ai", "cik": "1234567", "name": "Example AI", "aliases": ["ExampleAI"]},
           {"id": "openai", "name": "OpenAI", "aliases": ["OpenAI Group"]},
           {"id": "private", "name": "Still Private"}]

    def test_keys_cover_cik_name_and_aliases(self):
        self.assertEqual(preipo.catalog_keys(self.CAT[0]), ["cik:0001234567", "name:example ai", "name:exampleai"])
        self.assertEqual(preipo.catalog_keys(self.CAT[1]), ["name:openai"])

    def test_status_follows_the_filing_by_cik_or_by_name(self):
        ipos = [{"id": "x", "cik": "0001234567", "company_name": "EXAI Holdings", "status": "filed",
                 "filing_date": "2026-12-01"},
                {"id": "y", "cik": "0009999999", "company_name": "OpenAI Group PBC", "status": "amended"}]
        out = {c["id"]: c for c in preipo.catalog_with_status(self.CAT, ipos, today=date(2026, 12, 12))}
        self.assertEqual((out["example-ai"]["status"], out["example-ai"]["ipo_id"]), ("filed", "x"))
        self.assertEqual((out["openai"]["status"], out["openai"]["ipo_id"]), ("filed", "y"))
        self.assertEqual(out["private"]["status"], "watching")
        self.assertIsNone(out["openai"]["cik"])

    def test_dropped_thirty_days_after_listing(self):
        ipos = [{"id": "x", "cik": "1234567", "company_name": "x", "status": "listed", "actual_date": "2026-11-01"}]
        ids = [c["id"] for c in preipo.catalog_with_status(self.CAT, ipos, today=date(2026, 12, 12))]
        self.assertEqual(ids, ["openai", "private"])


if __name__ == "__main__":
    unittest.main()
