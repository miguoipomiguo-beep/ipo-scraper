"""python3 -m unittest discover tests"""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import insiders  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def read(name):
    with open(os.path.join(FIX, name)) as f:
        return f.read()


class Form4(unittest.TestCase):
    def test_sales_are_summed_with_a_share_weighted_price(self):
        r = insiders.parse_form4(read("form4_crwv_sale.xml"))
        self.assertEqual(r["filer"], "Agrawal Nitin")
        self.assertEqual(r["relation"], "Officer: Chief Financial Officer")
        self.assertEqual(r["tx_date"], "2026-12-01")
        self.assertGreater(r["shares"], 5000)
        self.assertTrue(49 < r["price"] < 53)
        self.assertAlmostEqual(r["value"], r["shares"] * r["price"], delta=r["value"] * 0.001)

    def test_a_filing_without_sales_is_not_a_sale(self):
        xml = read("form4_crwv_sale.xml").replace("<transactionCode>S</transactionCode>",
                                                    "<transactionCode>M</transactionCode>")
        self.assertIsNone(insiders.parse_form4(xml))


class Form144(unittest.TestCase):
    def test_planned_sale(self):
        r = insiders.parse_form144(read("form144_crwv.xml"))
        self.assertEqual(r["filer"], "NITIN AGRAWAL")
        self.assertEqual(r["relation"], "Officer")
        self.assertEqual(r["shares"], 64857)
        self.assertAlmostEqual(r["value"], 2741274.76)
        self.assertEqual(r["tx_date"], "2026-12-11")
        self.assertIsNone(r["price"])


class Helpers(unittest.TestCase):
    def test_raw_xml_path_drops_the_stylesheet_folder(self):
        self.assertEqual(insiders._raw_xml_path("xslF345X06/form4.xml"), "form4.xml")
        self.assertEqual(insiders._raw_xml_path("primary_doc.xml"), "primary_doc.xml")

    def test_notice_text_in_four_languages(self):
        rec = {"form": "4", "filer": "Jane Doe", "relation": "Officer: CEO", "shares": 120000, "price": 45.5,
               "value": 5460000}
        n = insiders.notice("ABC", "ABC Inc", rec)
        for k in ("title", "body", "title_ja", "body_ja", "title_ko", "body_ko", "title_de", "body_de"):
            self.assertTrue(n[k])
        self.assertIn("120,000", n["body"])
        self.assertIn("$5.5M", n["body"])
        n = insiders.notice("ABC", "ABC Inc", {**rec, "form": "144", "price": None})
        self.assertIn("Form 144", n["body"])

    def test_tracking_starts_at_listing_and_ends_after_400_days(self):
        state = {"tracked": {}, "seen": {}}
        ipos = [{"id": "a", "cik": "0000000001", "status": "listed", "actual_date": "2026-11-01", "ticker": "A"},
                {"id": "b", "cik": "0000000002", "status": "filed", "ticker": "B"},
                {"id": "c", "cik": "0000000003", "status": "listed", "actual_date": "2025-01-01", "ticker": "C"}]
        insiders.update_tracked(state, ipos, today=date(2026, 12, 12))
        self.assertEqual(sorted(state["tracked"]), ["1"])
        self.assertFalse(state["tracked"]["1"]["initialized"])
        insiders.update_tracked(state, [], today=date(2027, 12, 7))
        self.assertEqual(state["tracked"], {})


if __name__ == "__main__":
    unittest.main()
