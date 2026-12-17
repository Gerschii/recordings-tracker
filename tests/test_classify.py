import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import classify as C  # noqa: E402
import lenders  # noqa: E402

REC = "2026-11-20"


def doc(i, t, amt, rec=REC, dd="2026-11-10", bbls=("3012340056",)):
    return {"document_id": i, "doc_type": t, "amount": amt, "document_date": dd, "recorded_date": rec,
            "bbls": list(bbls)}


def run(docs, deeds=(), history=()):
    return C.classify(docs, C.summarize_amounts(docs), list(deeds), list(history))


class Grouping(unittest.TestCase):
    def test_same_lot_same_day_grouped_and_shared_lot_bridges(self):
        a = doc("A", "MTGE", 1, bbls=("3000010001",))
        b = doc("B", "AGMT", 1, bbls=("3000010001", "3000010002"))
        c = doc("C", "MTGE", 1, bbls=("3000010002",))
        other_day = doc("D", "MTGE", 1, rec="2026-11-21", bbls=("3000010001",))
        groups = sorted(C.group_transactions([a, b, c, other_day]), key=len)
        self.assertEqual([len(g) for g in groups], [1, 3])

    def test_cema_amounts(self):
        a = C.summarize_amounts([doc("M", "MTGE", 100_000), doc("G", "AGMT", 600_000.55)])
        self.assertTrue(a["is_cema"])
        self.assertEqual((a["loan_amount"], a["new_money"], a["primary"]["document_id"]), (600_000.55, 100_000, "G"))


class Purpose(unittest.TestCase):
    def test_purchase_from_window_deed(self):
        r = run([doc("M", "MTGE", 800_000)], deeds=[doc("D", "DEED", 1_000_000, rec="2026-11-19")])
        self.assertEqual((r["purpose"], r["price"]), (C.PURCHASE, 1_000_000))

    def test_nominal_deed_has_no_price(self):
        r = run([doc("M", "MTGE", 800_000)], deeds=[doc("D", "DEED", 10)])
        self.assertEqual((r["purpose"], r["price"]), (C.PURCHASE, None))

    def test_needs_history_when_not_purchase(self):
        docs = [doc("M", "MTGE", 800_000)]
        self.assertTrue(C.classify(docs, C.summarize_amounts(docs), [], None)["needs_history"])

    def test_free_and_clear(self):
        hist = [doc("D0", "DEED", 500_000, rec="2010-01-01"), doc("M0", "MTGE", 400_000, rec="2005-01-01")]
        self.assertEqual(run([doc("M", "MTGE", 300_000)], history=hist)["purpose"], C.CASHOUT_FREE_CLEAR)

    def test_cema_cashout_vs_rate_term(self):
        hist = [doc("D0", "DEED", 1, rec="2015-01-01"), doc("M0", "MTGE", 500_000, rec="2015-01-01")]
        big = [doc("M", "MTGE", 100_000), doc("G", "AGMT", 550_000)]   # gap 20%
        small = [doc("M", "MTGE", 50_000), doc("G", "AGMT", 480_000)]  # gap 10%
        self.assertEqual(run(big, history=hist)["purpose"], C.CASHOUT_CEMA)
        self.assertEqual(run(small, history=hist)["purpose"], C.RATE_TERM_CEMA)

    def test_satisfied_prior(self):
        hist = [doc("M0", "MTGE", 400_000, rec="2018-01-01"), doc("S0", "SAT", 0, rec="2026-11-25")]
        self.assertEqual(run([doc("M", "MTGE", 450_000)], history=hist)["purpose"], C.CASHOUT_REFI)
        self.assertEqual(run([doc("M", "MTGE", 430_000)], history=hist)["purpose"], C.RATE_TERM_REFI)

    def test_open_prior_smaller_new_is_heloc(self):
        hist = [doc("M0", "MTGE", 400_000, rec="2018-01-01")]
        self.assertEqual(run([doc("M", "MTGE", 100_000)], history=hist)["purpose"], C.HELOC)

    def test_prior_lien_ignores_liens_before_last_deed(self):
        hist = [doc("M0", "MTGE", 400_000, rec="2010-01-01"), doc("D0", "DEED", 900_000, rec="2012-01-01")]
        self.assertEqual(run([doc("M", "MTGE", 100_000)], history=hist)["purpose"], C.CASHOUT_FREE_CLEAR)

    def test_zero_amount_and_late_rules(self):
        hist = [doc("M0", "MTGE", 200_000, rec="2015-01-01")]
        zero_agmt = [doc("G", "AGMT", 0)]
        self.assertEqual(C.classify(zero_agmt, C.summarize_amounts(zero_agmt), [], None, lender_party=False)["purpose"], C.NOT_A_LOAN)
        self.assertEqual(C.classify(zero_agmt, C.summarize_amounts(zero_agmt), [], None, lender_party=True)["purpose"], C.MODIFICATION)
        self.assertEqual(C.classify(zero_agmt, C.summarize_amounts(zero_agmt), [], None, lender_party=True,
                                    package_types=["ASST", "AGMT"])["purpose"], C.RATE_TERM_CEMA)
        self.assertEqual(run([doc("M", "MTGE", 0)], history=hist)["purpose"], C.HELOC)
        late = run([doc("M", "MTGE", 300_000, dd="2024-01-01")], history=hist)
        self.assertNotEqual(late["purpose"], C.MODIFICATION)
        self.assertIn("recorded late", late["purpose_note"])
        cents = run([doc("M", "MTGE", 300_000.12)], history=hist)
        self.assertNotEqual(cents["purpose"], C.MODIFICATION)

    def test_lender_party(self):
        self.assertTrue(C.is_lender_party(True, None))
        self.assertTrue(C.is_lender_party(False, "POPULAR BANK"))
        self.assertTrue(C.is_lender_party(False, "CROSSCOUNTRY MORTGAGE, LLC"))
        self.assertFalse(C.is_lender_party(False, "THE CITY OF NEW YORK"))
        self.assertFalse(C.is_lender_party(False, "309 10TH OWNER LLC"))

    def test_cema_alone_is_never_modification(self):
        hist = [doc("M0", "MTGE", 500_000, rec="2015-01-01")]
        for agmt in (doc("G", "AGMT", 300_000.12), doc("G", "AGMT", 300_000, dd="2020-06-19")):
            self.assertEqual(run([agmt], history=hist)["purpose"], C.RATE_TERM_CEMA)

    def test_cema_with_cents_is_not_modification(self):
        hist = [doc("M0", "MTGE", 500_000, rec="2015-01-01")]
        cema = [doc("M", "MTGE", 50_000), doc("G", "AGMT", 512_345.67)]
        self.assertEqual(run(cema, history=hist)["purpose"], C.RATE_TERM_CEMA)


class Lenders(unittest.TestCase):
    def test_variants_collapse(self):
        keys = {lenders.canonical(n)[0] for n in (
            "JPMORGAN CHASE BANK, N.A.", "JPMORGAN CHASE BANK NA", "JPMORGAN CHASE BANK, NATIONAL ASSOCIATION",
            "JP MORGAN CHASE BANK N.A., ITS SUCCESSORS AND/OR ASSIGNS")}
        self.assertEqual(len(keys), 1)
        self.assertEqual(lenders.normalize_key("Popular Bank"), lenders.normalize_key("POPULAR BANK."))
        self.assertEqual(lenders.normalize_key("CLIFFCO, INC. DBA CLIFFCO MORTGAGE BANKERS"), "CLIFFCO")

    def test_dba_brand_is_shown(self):
        self.assertEqual(lenders.alias("CMG MORTGAGE, INC. DBA CMG HOME LOANS"), "CMG Home Loans")
        self.assertEqual(lenders.alias("HOMETOWN EQUITY MORTGAGE, LLC"), "theLender")
        self.assertEqual(lenders.alias("CITY NATIONAL BANK D/B/A RBC U.S. MORTGAGE"), "RBC U.S. Mortgage")
        self.assertEqual(lenders.normalize_key("DBA VETERANS UNITED HOME LOANS"), "VETERANS UNITED HOME LOANS")

    def test_mers(self):
        self.assertTrue(lenders.is_mers("MORTGAGE ELECTRONIC REGISTRATION SYSTEMS, INC."))
        self.assertTrue(lenders.is_mers("MERS"))
        self.assertTrue(lenders.is_mers("M.E.R.S., INC."))
        self.assertFalse(lenders.is_mers("MERSEY BANK"))


if __name__ == "__main__":
    unittest.main()
