import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import claude_batch as CB  # noqa: E402
import entities  # noqa: E402
import extract  # noqa: E402
import images  # noqa: E402
import rules  # noqa: E402

NO_KNOWN = {"company": [], "person": []}


class Images(unittest.TestCase):
    def test_page_order(self):
        self.assertEqual(images.page_order(1), [1])
        self.assertEqual(images.page_order(3), [1, 2, 3])
        self.assertEqual(images.page_order(8), [1, 2, 3, 8, 7, 6, 4, 5])

    def test_local_source_page_files_pdf_and_tiff(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "A").mkdir()
            for n in (10, 2, 1):  # numeric order, not lexical
                Image.new("L", (100 + n, 100), 255).save(root / "A" / f"p{n}.png")
            src = images.LocalDropSource(root)
            self.assertEqual(src.count("A"), 3)
            self.assertEqual(src.load("A", 3).width, 110)
            (root / "B").mkdir()
            frames = [Image.new("RGB", (200 + i, 300), "white") for i in range(4)]
            frames[0].save(root / "B" / "doc.pdf", save_all=True, append_images=frames[1:])
            self.assertEqual(src.count("B"), 4)
            self.assertEqual(src.load("B", 2).width, 201)
            (root / "C").mkdir()
            tif = [Image.new("L", (200 + i, 300), 255) for i in range(4)]
            tif[0].save(root / "C" / "doc.tif", save_all=True, append_images=tif[1:])
            self.assertEqual((src.count("C"), src.load("C", 4).width), (4, 203))
            self.assertFalse(src.available("MISSING"))
            png = images.encode_png(Image.new("RGB", (3000, 1000), "white"))
            with Image.open(__import__("io").BytesIO(png)) as im:
                self.assertEqual((im.width, im.mode), (1500, "L"))


FANNIE = '''(C) "MERS" is Mortgage Electronic Registration Systems, Inc. MERS is a separate corporation acting solely as a nominee for Lender.
(D) "Lender" is ACME HOME LOANS, LLC. Lender is a limited liability company organized and existing under the laws of Delaware.
Loan Originator Organization: Acme Home Loans, LLC NMLS ID: 123456
Loan Originator: Jane Q. Smith NMLS ID: 765432'''
CEMA = '''CONSOLIDATION, EXTENSION AND MODIFICATION AGREEMENT
"Lender" is JPMORGAN CHASE BANK, N.A., a national banking association organized and existing under the laws of the United States
Mortgage Broker: Best Brokers Inc.
NMLS ID 55555
Individual Loan Originator
Robert Jones
NMLS # 1112223'''


class Rules(unittest.TestCase):
    def test_lender_definitions(self):
        cases = {
            '(D) "Lender" is CITIZENS BANK, N. A.. tenders isa carparalion or association': "CITIZENS BANK, N.A.",
            # wordings seen on real recorded Brooklyn mortgages
            'acting solely as a nominee for Champions Funding, LLC, a Florida limited liability company and its successors and assigns ("Lender"), whose': "Champions Funding, LLC",
            'made available by CITIZENS BANK, N.A., whose address is 1 Citizens Plaza Providence, RI 02903 (hereafter "Lender"), the': "CITIZENS BANK, N.A.",
            '("Mortgagor") and The Bank of Princeton, the principal office of which is located at 183 Bayard Lane, Princeton, NJ 08540 ("Mortgagee"). WHEREAS': "The Bank of Princeton",
            'to LPM 401K TRUST , a New York limited liability company having an address at 1204 WEST BROADWAY, HEWLETT, NY, 11557 (hereinafter referred to as the "Mortgagee").': "LPM 401K TRUST",
            # OCR noise seen on the synthetic benchmark
            '(D) "Lender" is CROSSCOUNTRY MORTGAGE, LLC. Aeniler | isa i CORDAESHON or association which': "CROSSCOUNTRY MORTGAGE, LLC",
            '(D) “Lender” i is ARK MORTGAGE INC.. Lender i isa corporation': "ARK MORTGAGE INC",
            '(D) "Lender" is BRIGHTON BANK. Ranier) isa corporation or association which': "BRIGHTON BANK",
            '(D) "Lender" is TD BANK NA. Lender i is a. corporation 0 or association which': "TD BANK NA",
            'to ROCKET MORTGAGE, ine om a New York limited liability company ("Lender").': "ROCKET MORTGAGE",
            '(C) “Lender” is CITIZENS BANK, N.A. ISAOA/ATIMA. Lender is a national bank organized': "CITIZENS BANK, N.A.",
            '(D) "Lender" is WEBSTER BANK, NATIONAL ASSOCIATION. Lender is a national association': "WEBSTER BANK, NATIONAL ASSOCIATION",
            '"Lender" is JPMORGAN CHASE BANK, N.A., a national banking association organized and existing': "JPMORGAN CHASE BANK, N.A.",
            'made by 123 MAIN LLC to MAXIM CREDIT GROUP, LLC, a New York limited liability company ("Lender").': "MAXIM CREDIT GROUP, LLC",
            'MERS is acting solely as a nominee for Lender and Lender is a corporation.': None,
            '(C) "Lender" is Mortgage Electronic Registration Systems, Inc. as nominee': None,
        }
        for text, want in cases.items():
            self.assertEqual(rules.parse_lender(text), want, text)

    def test_originator_blocks(self):
        r = rules.parse(FANNIE)
        self.assertEqual((r["lender_name"], r["lender_nmls"]), ("ACME HOME LOANS, LLC", "123456"))  # LOO = lender
        self.assertIsNone(r["broker_name"])
        self.assertEqual((r["loan_officer_name"], r["loan_officer_nmls"]), ("Jane Q. Smith", "765432"))
        r = rules.parse(CEMA)
        self.assertEqual((r["broker_name"], r["broker_nmls"]), ("Best Brokers Inc", "55555"))
        self.assertEqual((r["loan_officer_name"], r["loan_officer_nmls"]), ("Robert Jones", "1112223"))
        self.assertEqual(r["loan_type_hint"], "CEMA")
        noisy = ["L0an 0riginator Organization: Citizens Bank, N.A. NMLS 1D: 433960",
                 "Loan Orginator Name: Pat Lee NMLS: 1876543",
                 "Loan Originator Oiyatiization: ARK MORTGAGE INC NMLS ID: 33768"]
        self.assertEqual(rules.parse_block(noisy, "broker"), ("Citizens Bank, N.A.", "433960"))
        self.assertEqual(rules.parse_block(noisy, "lo"), ("Pat Lee", "1876543"))

    def test_real_originator_layouts(self):
        """Layouts seen on recorded Brooklyn mortgages (OCR text as read)."""
        known = {"company": [], "person": []}
        cases = [
            (["Individual Loan Originator: Jimmy Joseph, NMLSR ID: 1577754",
              "Loan Originator Organization: CMG Mortgage, Inc. dba CMG Home Loans, NMLSR ID: 1820"],
             ("CMG Mortgage, Inc. dba CMG Home Loans", "1820", None, None, "Jimmy Joseph", "1577754")),
            (["Lender: JPMorgan Chase Bank, N.A.", "NMLS ID: 399798", "Loan Originator: QING QING XIANG", "NMLS ID: 624470"],
             ("JPMorgan Chase Bank, N.A.", "399798", None, None, "QING QING XIANG", "624470")),
            (['(B) "Lender" is Wells Fargo Bank, N.A.. Lender is organized and existing',
              "Loan Origination Organization: Wells Fargo Loan Originator: STEPHEN L LASCHER",
              "Bank N.A. NMLSR ID: 413936", "NMLSR ID: 399801"],
             ("Wells Fargo Bank, N.A.", "399801", None, None, "STEPHEN L LASCHER", "413936")),
            (["Loan Oriainator: Gary Anthony Walker. NMLSR iD 333476 = |",
              "Loan Originator Oradnization: YourApprovea Fundina Coro. NVILSRK iD 61661 |",
              "Loan Originator OrGanization: UNIFED WHOLESALE MORTGAGE. LLC. NMLSR ID 3038"],
             ("UNIFED WHOLESALE MORTGAGE. LLC", "3038", "YourApprovea Fundina Coro", "61661", "Gary Anthony Walker", "333476")),
            (["{oan Originator: Yuda E Green m. NMLSR ID 2067097 =~ |",
              "Loan Qridinator Organization: Tne Mint Capital Inc, NMLOR ID 1628334 _",
              "LOan Uriginator Wrganization: (Vreditor}) Rocket Mortgage, LLC, NVILOR IV oVoU"],
             ("Rocket Mortgage, LLC", None, "Tne Mint Capital Inc", "1628334", "Yuda E Green", "2067097")),
        ]
        for lines, want in cases:
            r = rules.finalize(rules.parse("\n".join(lines)), {}, known)
            got = tuple(r[f] for f in ("lender_name", "lender_nmls", "broker_name", "broker_nmls",
                                       "loan_officer_name", "loan_officer_nmls"))
            self.assertEqual(got, want, lines[0])

    def test_signature_page_from_footer(self):
        self.assertEqual(rules.signature_page(3, "text\nForm 3033 07/2021 Page 1 of 20"), 22)
        self.assertIsNone(rules.signature_page(1, "RECORDING AND ENDORSEMENT COVER PAGE PAGE 1 OF 26"))
        self.assertIsNone(rules.signature_page(2, "no footer here"))

    def test_implausible_lender_rejected(self):
        self.assertIsNone(rules.parse_lender('(D) "Lender" is i isa corporation or association which exists under the laws'))

    def test_snap_to_acris_party_name(self):
        known = {"company": [], "person": []}
        r = rules.finalize({"lender_name": "Cit IZENS BAN K, N.A."}, {}, known, ["CITIZENS BANK, N.A."])
        self.assertEqual(r["lender_name"], "CITIZENS BANK, N.A.")
        r = rules.finalize({"lender_name": "ROCKET MORTGAGE"}, {}, known, ["ROCKET MORTGAGE, LLC"])
        self.assertEqual(r["lender_name"], "ROCKET MORTGAGE, LLC")
        r = rules.finalize({"lender_name": "ARK MORTGAGE INC"}, {}, known, ["MORTGAGE ELECTRONIC REGISTRATION SYSTEMS, INC."])
        self.assertEqual(r["lender_name"], "ARK MORTGAGE INC")  # MERS is never a snap target
        r = rules.finalize({"lender_name": "BRIGHTON BANK"}, {}, known, ["LEAD BANK"])
        self.assertEqual(r["lender_name"], "BRIGHTON BANK")    # a different lender stays as read

    def test_finalize_loo_is_lender_and_verification(self):
        cache = {"123456": {"official_name": "Acme Home Loans, LLC", "type": "company"},
                 "765432": {"official_name": "Jane Quinn Smith", "type": "individual"}}
        f = rules.finalize(rules.parse(FANNIE), cache, NO_KNOWN)
        self.assertIsNone(f["broker_name"])
        self.assertEqual(f["lender_nmls"], "123456")
        self.assertEqual(f["verification"], {"lender": "verified", "broker": None, "lo": "verified"})
        self.assertEqual((f["lender_name"], f["loan_officer_name"]), ("Acme Home Loans, LLC", "Jane Quinn Smith"))
        self.assertEqual(rules.needs_claude(f), [])

    def test_verification_statuses(self):
        cache = {"1": {"official_name": "Rocket Mortgage, LLC", "type": "company"},
                 "2": {"official_name": "Pat Lee", "type": "individual"}}
        self.assertEqual(rules.verify("ROCKET MORTGAGE LLC", "1", cache, False), "verified")
        self.assertEqual(rules.verify("Wells Fargo Bank", "1", cache, False), "mismatch")
        self.assertEqual(rules.verify("Pat Lee", "2", cache, False), "mismatch")  # individual ID on a company
        self.assertEqual(rules.verify("Someone", "999", cache, True), "unverified")
        self.assertEqual(rules.verify("Someone", None, cache, True), "no_nmls")
        self.assertIsNone(rules.verify(None, None, cache, True))

    def test_fuzzy_correction_snaps_ocr_typos_only(self):
        known = ["CrossCountry Mortgage", "JPMorgan Chase"]
        self.assertEqual(rules.correct("CROSSCOUNTRY MORTGAGE LEC", known, False), "CrossCountry Mortgage")
        self.assertEqual(rules.correct("Cross River Bank", known, False), "Cross River Bank")

    def test_needs_claude_reasons(self):
        f = rules.finalize(rules.parse(FANNIE), {}, NO_KNOWN)  # nothing in the NMLS cache
        self.assertEqual(f["verification"]["lender"], "unverified")
        self.assertEqual(rules.needs_claude(f), [])  # unverified alone doesn't justify a Claude call
        f = rules.finalize(rules.parse("Loan Originator: NMLS ID:\nsome text"), {}, NO_KNOWN)
        self.assertEqual(rules.needs_claude(f), ["lender not found", "loan officer block not parsed"])
        f = rules.finalize(rules.parse("Business purpose loan, no originator block"), {}, NO_KNOWN)
        self.assertEqual(rules.needs_claude(f, acris_lender=True), [])  # ACRIS already names the lender
        self.assertEqual(rules.needs_claude(f), ["lender not found"])
        bad = rules.finalize(rules.parse(FANNIE), {"123456": {"official_name": "Other Bank", "type": "company"}}, NO_KNOWN)
        self.assertIn("lender name doesn't match NMLS record", rules.needs_claude(bad))


class Batch(unittest.TestCase):
    def test_request_shape(self):
        req = CB.build_request("2026112400962001", {"doc_type": "MTGE", "amount": 1.0, "recorded_date": "2026-11-24"},
                               CB.PRIMARY_MODEL, [(1, b"png")], {"lender_name": "ACME", "broker_name": None})
        p = req["params"]
        self.assertEqual(req["custom_id"], "2026112400962001")
        self.assertEqual(p["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(p["output_config"]["format"]["type"], "json_schema")
        self.assertNotIn("fallbacks", p)  # Batches API rejects it
        self.assertIn('"lender_name": "ACME"', p["messages"][0]["content"][-1]["text"])
        self.assertGreater(len(CB.SYSTEM) / 4, 512)  # roughly above Haiku 5.5's 512-token cache minimum

    def test_batch_cost(self):
        u = {"input_tokens": 3000, "output_tokens": 200, "cache_read_input_tokens": 700, "cache_creation_input_tokens": 0}
        self.assertAlmostEqual(CB.cost(CB.PRIMARY_MODEL, u), 0.5 * (3000 * 0.10 + 700 * 0.01 + 200 * 0.50) / 1e6)

    def test_collect_parses_results(self):
        ok = NS(custom_id="D1", result=NS(type="succeeded", message=NS(
            stop_reason="end_turn", usage=NS(input_tokens=100, output_tokens=10, cache_read_input_tokens=0,
                                             cache_creation_input_tokens=0),
            content=[NS(type="text", text=json.dumps({"lender_name": "MERS", "lender_nmls": "NMLS 12-34",
                                                      "broker_nmls": None, "loan_officer_nmls": "77777",
                                                      "confidence": "high"}))])))
        err = NS(custom_id="D2", result=NS(type="errored", error=NS(error=NS(type="overloaded_error"))))
        client = NS(messages=NS(batches=NS(retrieve=lambda i: NS(processing_status="ended"),
                                           results=lambda i: [ok, err])))
        with tempfile.TemporaryDirectory() as d:
            old = CB.BATCHES_FILE
            CB.BATCHES_FILE = Path(d) / "b.json"
            try:
                CB.BATCHES_FILE.write_text(json.dumps({"msgbatch_1": {"model": CB.PRIMARY_MODEL, "documents": ["D1", "D2"]}}))
                items = CB.collect(client)
                self.assertTrue(json.loads(CB.BATCHES_FILE.read_text())["msgbatch_1"]["collected"])
                self.assertEqual(CB.collect(client), [])  # never collected twice
            finally:
                CB.BATCHES_FILE = old
        r = items[0]["result"]
        self.assertEqual((r["lender_name"], r["lender_nmls"], r["confidence"]), (None, "1234", "low"))
        self.assertEqual(items[1]["error"], "errored: overloaded_error")


def record(doc_id="D1", status="needs_claude", **result):
    base = dict.fromkeys(rules.FIELDS)
    base.update(confidence="low", source_pages=[1], loan_type_hint=None, interest_rate_if_shown=None, **result)
    return {"document_id": doc_id, "doc_type": "MTGE", "recorded_date": "2026-11-24", "status": status,
            "method": "rules", "result": dict(base), "rules_result": dict(base), "why": ["lender not found"],
            "verification": {}, "flags": {"saw_nmls": True, "saw_lo_anchor": True}, "claude": [],
            "ocr": {"pages_total": 9, "pages_ocred": [1, 9, 8, 7], "mean_conf": 80}}


def item(model, result=None, error=None):
    return {"document_id": "D1", "model": model, "batch_id": "b1", "result": result, "error": error,
            "usage": {"input_tokens": 10, "output_tokens": 1}, "cost_usd": 0.001}


class ClaudeMerge(unittest.TestCase):
    def test_haiku_success_fills_gaps_from_ocr(self):
        rec = record(loan_officer_name="Pat Lee", loan_officer_nmls="1876543")
        extract.apply_claude(rec, item(CB.PRIMARY_MODEL, {"lender_name": "ACME BANK", "confidence": "high",
                                                          "loan_officer_name": None, "loan_officer_nmls": None}), {}, NO_KNOWN)
        self.assertEqual(rec["status"], "done")
        self.assertEqual((rec["result"]["lender_name"], rec["result"]["loan_officer_nmls"]), ("ACME BANK", "1876543"))
        self.assertEqual(rec["method"], f"claude:{CB.PRIMARY_MODEL}")

    def test_low_confidence_escalates_once_then_review(self):
        rec = record()
        extract.apply_claude(rec, item(CB.PRIMARY_MODEL, {"lender_name": None, "confidence": "low"}), {}, NO_KNOWN)
        self.assertEqual(rec["status"], "escalate")
        extract.apply_claude(rec, {**item(CB.FALLBACK_MODEL, {"lender_name": None, "confidence": "low"}), "batch_id": "b2"}, {}, NO_KNOWN)
        self.assertEqual(rec["status"], "needs_review")

    def test_batch_error_retried_once(self):
        rec = record()
        extract.apply_claude(rec, item(CB.PRIMARY_MODEL, error="errored: overloaded_error"), {}, NO_KNOWN)
        self.assertEqual(rec["status"], "claude_retry")
        extract.apply_claude(rec, {**item(CB.PRIMARY_MODEL, error="expired"), "batch_id": "b2"}, {}, NO_KNOWN)
        self.assertEqual(rec["status"], "needs_review")

    def test_cap_and_in_flight(self):
        recs = {f"D{i}": {**record(f"D{i}"), "recorded_date": f"2026-11-{10 + i}"} for i in range(5)}
        recs["D4"]["status"] = "done"
        send, over = extract.select_for_claude(recs, set(recs), {"D3"}, 2, True)
        self.assertEqual(([r["document_id"] for r in send], [r["document_id"] for r in over]), (["D2", "D1"], ["D0"]))
        send, over = extract.select_for_claude(recs, set(recs), set(), 50, False)
        self.assertEqual((len(send), len(over)), (0, 4))


def txn(i, lender_raw=None, docs=("MTGE",)):
    return {"document_id": f"T{i}", "lender_raw": lender_raw, "mers": False, "recorded_date": "2026-11-24",
            "documents": [{"document_id": f"T{i}" if k == 0 else f"T{i}-{k}", "doc_type": t}
                          for k, t in enumerate(docs)], "loan_amount": 500000}


def done(doc_id, **result):
    r = record(doc_id, status="done", **result)
    r["result"]["confidence"] = "high"
    r["why"] = []
    return r


class Entities(unittest.TestCase):
    def test_nmls_merges_party_and_extracted_names(self):
        txns = [txn(1, "JPMORGAN CHASE BANK, N.A."), txn(2), txn(3, "JPMORGAN CHASE BANK NA")]
        ex = {"T2": done("T2", lender_name="JPMorgan Chase Bank, N.A.", lender_nmls="399798"),
              "T3": done("T3", lender_name="JPMORGAN CHASE BANK, N.A.", lender_nmls="399798")}
        entities.resolve(txns, ex, nmls_cache={})
        self.assertEqual({t["lender_key"] for t in txns}, {"nmls:399798"})
        self.assertEqual([t["lender_source"] for t in txns], ["acris_party", "document", "document"])
        self.assertEqual([t["review"] for t in txns], [[], [], []])
        self.assertFalse(any(t["verified"] for t in txns))

    def test_cache_verifies_and_flags_mismatch_without_reocr(self):
        cache = {"399798": {"official_name": "JPMorgan Chase Bank, N.A.", "type": "company"}}
        txns = [txn(1), txn(2)]
        ex = {"T1": done("T1", lender_name="JPMORGAN CHASE BANK NA", lender_nmls="399798"),
              "T2": done("T2", lender_name="Rocket Mortgage, LLC", lender_nmls="399798")}
        entities.resolve(txns, ex, nmls_cache=cache)
        self.assertEqual((txns[0]["lender"], txns[0]["verified"], txns[0]["review"]), ("JPMorgan Chase Bank, N.A.", True, []))
        self.assertFalse(txns[1]["verified"])
        self.assertIn("lender name doesn't match its NMLS record", txns[1]["review"])

    def test_review_reasons_and_broker_equal_to_lender_dropped(self):
        txns = [txn(1), txn(2), txn(3)]
        ex = {"T1": done("T1", lender_name="ACME BANK", broker_name="Acme Bank, N.A."),
              "T2": record("T2", status="needs_review"),
              "T3": record("T3", status="claude_pending")}
        entities.resolve(txns, ex, nmls_cache={})
        self.assertIsNone(txns[0]["broker"])
        self.assertIn("lender not found", txns[1]["review"])
        self.assertIn("low confidence", txns[1]["review"])
        self.assertEqual(txns[1]["extract_status"], "review")
        self.assertEqual(txns[2]["extract_status"], "pending")

    def test_cema_merges_fields_across_documents_primary_first(self):
        t = txn(1, docs=("AGMT", "MTGE"))
        ex = {"T1": done("T1", lender_name="ACME BANK"),
              "T1-1": done("T1-1", lender_name="OTHER", loan_officer_name="Bob Jones", loan_officer_nmls="55")}
        entities.resolve([t], ex, nmls_cache={})
        self.assertEqual((t["lender"], t["lo"], t["lo_nmls"]), ("ACME BANK", "Bob Jones", "55"))


if __name__ == "__main__":
    unittest.main()
