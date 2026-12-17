import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import classify as C  # noqa: E402
import coops  # noqa: E402


def sale(unit, rec, amount=500_000, buyers=("SMITH, ANN",), block=100, lot=5):
    return {"document_id": f"S{unit}{rec}", "doc_type": "RPTT", "amount": amount, "document_date": rec,
            "recorded_date": rec, "block": block, "lot": lot, "unit": coops.unit_key(unit),
            "buyers": list(buyers), "sellers": ["JONES, BOB"]}


def loan(unit="4B", rec="2026-11-20", borrowers=("SMITH, ANN",)):
    return {"document_id": "L1", "block": 100, "lot": 5, "unit": unit, "recorded_date": rec,
            "borrowers": list(borrowers)}


class Coops(unittest.TestCase):
    def test_unit_key(self):
        self.assertEqual(coops.unit_key("Apt 4-B"), coops.unit_key("4B"))
        self.assertEqual(coops.unit_key("#04B"), "4B")

    def test_purchase_matches_same_apartment(self):
        t = loan()
        coops.classify_coop(t, [sale("4B", "2026-10-01"), sale("5C", "2026-11-19")])
        self.assertEqual(t["purpose"], C.PURCHASE)
        self.assertEqual(t["price"], 500_000)
        self.assertEqual(t["buyers"], ["SMITH, ANN"])

    def test_refi_when_no_sale(self):
        t = loan()
        coops.classify_coop(t, [sale("5C", "2026-11-19"), sale("4B", "2025-01-01")])
        self.assertEqual(t["purpose"], C.COOP_REFI)

    def test_old_zero_transfer_is_not_the_purchase(self):
        t = loan()
        coops.classify_coop(t, [sale("4B", "2026-04-01", amount=0)])
        self.assertEqual(t["purpose"], C.COOP_REFI)
        t = loan()
        coops.classify_coop(t, [sale("4B", "2026-04-01", amount=900_000)])
        self.assertEqual(t["purpose"], C.PURCHASE)

    def test_no_unit_needs_name_match(self):
        t = loan(unit=None)
        coops.classify_coop(t, [sale(None, "2026-11-01", buyers=("DOE, JOHN",))])
        self.assertEqual(t["purpose"], C.COOP_REFI)
        coops.classify_coop(t, [sale(None, "2026-11-01")])
        self.assertEqual(t["purpose"], C.PURCHASE)


if __name__ == "__main__":
    unittest.main()
