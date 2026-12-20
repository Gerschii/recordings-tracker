"""Rules-based parsing of OCR text from recorded mortgages, plus fuzzy name matching and NMLS verification.

Targets the Fannie Mae/Freddie Mac uniform security instrument (NY 3033) and the NY CEMA forms
(3172 and the gap mortgage), which define:
    (C) "Lender" is ACME BANK, N.A.. Lender is a national association organized and existing ...
and carry the federally required originator block, usually on page 1 or the signature page:
    Loan Originator Organization: Acme Mortgage LLC   NMLS ID: 123456
    Loan Originator: Jane Q. Smith                    NMLS ID: 765432
"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path

import lenders

ROOT = Path(__file__).resolve().parent.parent
NMLS_DIR = ROOT / "data" / "nmls"
VERIFY_THRESHOLD = 0.85   # name similarity needed to call an NMLS match verified
CORRECT_THRESHOLD = 0.90    # OCR'd name this close to a known name gets the known spelling
DOC_NAME_THRESHOLD = 0.80   # OCR'd lender this close to the document's own ACRIS party name takes that name

Q = r"[\"'“”‘’`]{0,2}"
NMLS_WORD = r"N\s?M\s?L\s?S"
NMLS_ID = NMLS_WORD + r"\s*(?:[\(\[]?\s*(?:[I1l]\.?D\.?|#|No\.?|Number|Unique\s+Identifier)\s*[\)\]]?\s*){0,2}[:#.\-]?\s*(\d[\d\s]{2,9}\d)"
ORIG = r"(?:Mortgage\s+)?L[o0]an\s+[O0]ri?gi?nat(?:or|ion)"
ANCHORS = {
    "broker": re.compile(r"(?:" + ORIG + r"\s+Organi[sz]ation|Mortgage\s+Broker)(?:'s)?(?:\s*\(?\s*LOO\s*\)?)?", re.I),
    "lo": re.compile(r"(?:Individual\s+)?(?:" + ORIG + r"(?!\s+\S*(?:ation|zation)\b)|L[o0]an\s+[O0]fficer)(?:'s)?", re.I),
}
# The definition: (C) "Lender" is NAME. Lender is a ... organized and existing ...
# The anchor needs a quote or an (X) label so "Lender is a corporation" sentences don't match.
LENDER_ANCHOR = re.compile(r"(?:[\"'“”‘’]\s*|\(\s*[A-Za-z]\s*\)\s*)L\s?ender\s*[\"'“”‘’]{0,2}\s+(?:[a-z|!1]{1,2}\s+)?is\s+", re.I)
LENDER_END = re.compile(
    r"\.\s*\.|"                                             # "N.A.." double period
    r"[.,;]?\s+[A-Za-z|!1]{0,3}[ea]nder'?s?\s+(?:is|isa)\b|"  # Lender is a ... (OCR-tolerant: tenders isa)
    r",\s+an?\s+[\w\s,.()&-]{0,80}?(?:organi[sz]ed|exist(?:s|ing)\s+under)|\s+(?:organi[sz]ed|exist(?:s|ing)\s+under)\b|"
    r"\s+Lender'?s\s+address",
    re.I)
# Case-sensitive terminators for OCR-mangled "Lender is a corporation ...": "Lender i isa", "Ranier) isa",
# "Aeniler | isa", and a sentence end before a lower-case word ("LLC. Lender"), except after N.A. / F.S.B.
LENDER_END_CS = re.compile(
    r"[.,;]?\s+['‘’\x22]?[A-Za-z|!1]{0,3}[ea]n[a-z]{0,4}\)?\s+(?:[a-z|!1\\]{1,2}\s+)?is\s?a\b|"
    r"(?<!\b[A-Z])\.\s+(?=[A-Z|][a-z])")
IMPLAUSIBLE = re.compile(r"\b(?:isa|corporation\s+or|association\s+which|exists|organized|under\s+the\s+laws)\b", re.I)
LENDER_PAREN = re.compile(r"(?:to|of|and|favor\s+of|nominee\s+for)\W{0,2}\s+(?P<name>[A-Z0-9][A-Za-z0-9&.,;:'‘’/ -]{2,120}?)(?:,\s*(?:[^\s,]{1,5}\s+){0,3}?an?\s+[^()\x22]{0,90}?)?\s*,?\s*\(\s*(?:the\s+|herein(?:after)?\s+(?:called\s+)?)?"
                          + Q + r"\s*(?:Lender|Mortgagee)\s*" + Q + r"\s*\)", re.S)
ENTITY_TAIL = re.compile(r",?\s+an?\s+(?:national\s+(?:banking\s+)?association|federal\s+savings|"
                         r"(?:new\s+york|delaware|california|[a-z]+)\s+(?:limited\s+liability\s+company|corporation|"
                         r"banking\s+corporation|state\s+chartered)|limited\s+liability\s+company|corporation)\b.*$", re.I)
JUNK_TAIL = re.compile(r"\s*(?:,|\b)\s*(?:its\s+successors?.*|ISAOA.*|ATIMA.*|and/or\s+assigns.*|" + NMLS_WORD + r".*)$", re.I)
RATE = re.compile(r"(?:interest\s+rate|yearly\s+rate|rate\s+of\s+interest)[^%\n]{0,40}?(\d{1,2}\.\d{1,4})\s*%", re.I)
HINTS = [
    (re.compile(r"CREDIT\s+LINE\s+MORTGAGE|HOME\s+EQUITY\s+LINE\s+OF\s+CREDIT|OPEN[- ]END\s+MORTGAGE", re.I), "HELOC / line of credit"),
    (re.compile(r"CONSOLIDATION,?\s+EXTENSION\s+AND\s+MODIFICATION|CONSOLIDATED\s+NOTE", re.I), "CEMA"),
    (re.compile(r"REVERSE\s+MORTGAGE|HOME\s+EQUITY\s+CONVERSION", re.I), "reverse mortgage"),
    (re.compile(r"BUILDING\s+LOAN|CONSTRUCTION\s+LOAN", re.I), "construction"),
    (re.compile(r"LOAN\s+MODIFICATION\s+AGREEMENT", re.I), "modification"),
    (re.compile(r"BUSINESS\s+PURPOSE|COMMERCIAL\s+(?:MORTGAGE|LOAN)|ASSIGNMENT\s+OF\s+LEASES\s+AND\s+RENTS", re.I), "commercial"),
]
FIELDS = ("lender_name", "lender_nmls", "broker_name", "broker_nmls", "loan_officer_name", "loan_officer_nmls")


def _clean_name(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s).strip(" :;,.-\"'“”‘’")
    s = re.sub(r"(?<=\w)[:;](?=\s)|(?<=\s)['‘’](?=\w)", "", s)  # OCR specks: "GOLDMAN: SACHS", "‘LLC"
    s = JUNK_TAIL.sub("", s).strip(" :;,.-")
    s = re.sub(r"^(?:Name|is)\s*[:\-]?\s*", "", s, flags=re.I).strip(" :;,.-")
    if re.search(r"\b(?:[A-Z]\.){1,3}[A-Z]$", s):  # keep the final period of N.A. / F.S.B.
        s += "."
    if len(s) < 3 or not re.search(r"[A-Za-z]{2}", s) or re.fullmatch(r"(?i)(n/?a|none|not applicable)", s):
        return None
    return s


def _nmls(s: str | None) -> str | None:
    if not s:
        return None
    d = re.sub(r"\D", "", s)
    return d if 3 <= len(d) <= 8 else None


LENDER_DEFINED = re.compile(
    r"(?:made\s+available\s+by|in\s+favor\s+of|\bto|\band|\bby)\s+(?P<name>[A-Z0-9][A-Za-z0-9&.,'’/ -]{2,90}?)"
    r",?\s+(?:whose\s+address|the\s+principal\s+office|having\s+(?:an\s+)?(?:address|offices?)|with\s+an?\s+(?:address|office)|"
    r"located\s+at|an?\s+[A-Za-z ]{3,60}?(?:company|corporation|association|bank)\b)"
    r"[^()]{0,220}?\(\s*(?:hereafter|hereinafter|herein)?\s*(?:called\s+|referred\s+to\s+as\s+)?(?:the\s+)?"
    + Q + r"\s*(?:Lender|Mortgagee)\s*" + Q + r"\s*\)")


def plausible(name: str) -> bool:
    """Reject OCR soup: a lender name is short and has no run of lower-case prose."""
    if len(name) > 90 or IMPLAUSIBLE.search(name):
        return False
    prose = re.findall(r"\b[a-z]{3,}\b", name)
    return len(prose) < 2


def parse_lender(flat: str) -> str | None:
    flat = re.sub(r"\b([A-Z])\.\s(?=[A-Z]\.)", r"\1.", flat)  # "N. A." -> "N.A."
    for m in LENDER_ANCHOR.finditer(flat):
        chunk = flat[m.end():m.end() + 220]
        ends = [m2.start() for m2 in (LENDER_END.search(chunk), LENDER_END_CS.search(chunk)) if m2]
        name = chunk[:min(ends)] if ends else chunk[:120]
        name = _clean_name(ENTITY_TAIL.sub("", name))
        if name and plausible(name) and not lenders.is_mers(name) and not re.match(r"(?i)(a|an|the)\s+(person|party)", name):
            return name
    for m in LENDER_PAREN.finditer(flat):
        name = _clean_name(ENTITY_TAIL.sub("", m.group("name")))
        if name and plausible(name) and not lenders.is_mers(name):
            return name
    for m in LENDER_DEFINED.finditer(flat):
        name = _clean_name(m.group("name"))
        if name and plausible(name) and not lenders.is_mers(name) and not re.search(r"(?i)\b(borrower|mortgagor)\b", name):
            return name
    return None


def parse_block(lines: list[str], role: str) -> tuple[str | None, str | None]:
    """Name + NMLS ID following an originator anchor; looks at the anchor line and the next 2."""
    anchor = ANCHORS[role]
    for i, line in enumerate(lines):
        m = anchor.search(line)
        if not m:
            continue
        rest = line[m.end():]
        window = " ".join([rest] + lines[i + 1:i + 3])
        idm = re.search(NMLS_ID, window, re.I)
        nmls = _nmls(idm.group(1)) if idm else None
        name_part = rest
        if idm and idm.start() < len(rest):
            name_part = rest[:idm.start()]
        name_part = re.sub(r"^\s*(?:Name)?\s*[:\-]?\s*", "", name_part)
        name = _clean_name(re.sub(NMLS_WORD + r".*$", "", name_part, flags=re.I))
        if not name and i + 1 < len(lines) and not ANCHORS["broker"].search(lines[i + 1]) and not ANCHORS["lo"].search(lines[i + 1]):
            name = _clean_name(re.sub(NMLS_WORD + r".*$", "", lines[i + 1], flags=re.I))
        if role == "lo" and name and len(name.split()) > 6:
            name = None
        if name or nmls:
            return name, nmls
    return None, None


# ---------------------------------------------------------------- originator blocks (real-world layouts)
# Seen on recorded Brooklyn mortgages:
#   Individual Loan Originator: Jimmy Joseph, NMLSR ID: 1577754            (one line per role)
#   Loan Originator Organization: (Creditor) Rocket Mortgage, LLC, NMLSR ID 3030   ("Creditor" = the lender)
#   Lender: East West Bank / NMLS ID: 469761 / Loan Originator: Nana Zhao / NMLS ID: 2418809   (IDs on the next line)
#   Loan Origination Organization: Wells Fargo   Loan Originator: STEPHEN L LASCHER          (two columns)
#   Bank N.A. NMLSR ID: 413936 / NMLSR ID: 399801
_OR = r"[OQU0]r\w{2,6}?(?:t[o0]r|t[il1][o0]n)"                      # Originator / Origination, OCR-tolerant
_LOAN = r"[L{(\[|]?[o0O]an\s+"
LABEL = re.compile(
    r"(?P<org>(?:Mortgage\s+)?" + _LOAN + _OR + r"\s+\S?r\S{3,10}?[il1]?on\b|Mortgage\s+Broker(?:age)?)"
    r"|(?P<lo>(?:Individual\s+)?" + _LOAN + _OR + r"(?!\s+\S?r\S{3,10}?on\b)|L[o0]an\s+[O0]fficer)"
    r"|(?P<lender>^\W{0,3}Lender(?=\s*:))", re.I)
NMLS_FUZZY = re.compile(r"(?:N\s?[MV]\s?[IL1|]{1,2}\s?[SO5]?\s?R?K?|NMLS)\s*(?:[|I1li\[(]?\s*[DdOo0])?\s*(?:#|No\.?)?\s*[:#.]?\s*(\d[\d ]{1,9}\d)\b")


def parse_originators(lines: list[str]) -> list[dict]:
    """Labelled entries in reading order: {role: org|lo|lender, name, nmls, creditor}."""
    entries: list[dict] = []
    for idx, raw in enumerate(lines):
        line = raw.strip()
        labels = list(LABEL.finditer(line))
        if not labels:
            # "Bank N.A. NMLSR ID: 413936" / "NMLS ID: 469761": an ID (and maybe the rest of a name)
            # for the earliest entry still missing one
            m = NMLS_FUZZY.search(line)
            open_ = [e for e in entries if not e["nmls"] and idx - e["line"] <= 3]
            if m and open_:
                cont = line[:m.start()].strip(" ,.;:|")
                if cont and len(cont.split()) > 4 or re.search(r"[a-z]{4,}", cont):
                    cont = ""
                pair = [e for e in open_ if e["line"] == open_[0]["line"]]
                if cont and len(pair) == 2:
                    # two columns: "Bank N.A. NMLSR ID: 413936" = left column's name continues,
                    # right column's ID (the left one's ID sits a line lower)
                    left, right = pair
                    left["name"] = f"{left['name']} {cont}" if left["name"] else cont
                    right["nmls"] = re.sub(r"\D", "", m.group(1))
                else:
                    e = open_[0]
                    e["nmls"] = re.sub(r"\D", "", m.group(1))
                    if cont and e["name"]:
                        e["name"] = f"{e['name']} {cont}"
            continue
        for i, m in enumerate(labels):
            end = labels[i + 1].start() if i + 1 < len(labels) else len(line)
            value = line[m.end():end].lstrip(" :;.-")
            creditor = bool(re.search(r"\(?\W?[CV]r\w{0,2}d\w{0,3}t\w{0,2}r\W?\)?", value[:16]))
            if creditor:
                value = re.sub(r"^\(?\W?[CV]r\w{0,2}d\w{0,3}t\w{0,2}r\W?\)?\s*", "", value)
            idm = NMLS_FUZZY.search(value)
            name = value[:idm.start()] if idm else re.split(r"\bN[MV][IL1|]", value)[0]
            role = "org" if m.group("org") else "lo" if m.group("lo") else "lender"
            name = _clean_name(name)
            if name and not plausible(name):
                name = None
            if role == "lo" and name:
                name = re.sub(r"\s+[a-z]$", "", name)  # OCR speck after the name: "Yuda E Green m"
            if role == "lo" and name and (len(name.split()) > 6 or re.search(r"(?i)\b(organi|company|inc|llc)\b", name)):
                name = None
            entries.append({"role": role, "name": name, "nmls": re.sub(r"\D", "", idm.group(1)) if idm else None,
                            "creditor": creditor, "line": idx})
    return [e for e in entries if e["name"] or e["nmls"]]


def apply_originators(out: dict, entries: list[dict]) -> dict:
    """Fill lender / broker / LO fields from labelled entries. Explicit labels beat the generic parser."""
    los = [e for e in entries if e["role"] == "lo" and e["name"]]
    if los:
        best = next((e for e in los if e["nmls"]), los[0])
        out["loan_officer_name"], out["loan_officer_nmls"] = best["name"], best["nmls"]
    orgs = [e for e in entries if e["role"] == "org" and e["name"]]
    creditor = next((e for e in orgs if e["creditor"]), None) or next((e for e in entries if e["role"] == "lender"), None)
    if not creditor and len(orgs) >= 2:
        creditor = orgs[-1]  # Form 3033 lists the broker's LOO first and the creditor's last
    if not creditor and len(orgs) == 1:
        o = orgs[0]
        same = not out.get("lender_name") or similarity(o["name"], out["lender_name"]) >= VERIFY_THRESHOLD
        creditor = o if same else None  # one LOO: the lender itself, unless the "Lender" definition names someone else
    if creditor:
        out["lender_name"] = out.get("lender_name") or creditor["name"]
        out["lender_nmls"] = creditor["nmls"] or out.get("lender_nmls")
    brokers = [e for e in orgs if e is not creditor]
    if orgs:  # the labelled block is authoritative: drop whatever the generic parser guessed
        out["broker_name"] = out["broker_nmls"] = None
    if brokers:
        out["broker_name"], out["broker_nmls"] = brokers[0]["name"], brokers[0]["nmls"]
    return out


def parse(text: str) -> dict:
    """Parse OCR text of one or more pages. Missing fields are None."""
    text = text.replace("“", '"').replace("”", '"')
    flat = re.sub(r"\s+", " ", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    out = dict.fromkeys(FIELDS)
    out["lender_name"] = parse_lender(flat)
    out["broker_name"], out["broker_nmls"] = parse_block(lines, "broker")
    out["loan_officer_name"], out["loan_officer_nmls"] = parse_block(lines, "lo")
    entries = parse_originators(lines)
    apply_originators(out, entries)
    out["saw_block"] = any(e["role"] != "lender" or e["nmls"] for e in entries)
    if out["broker_name"] and lenders.is_mers(out["broker_name"]):
        out["broker_name"] = out["broker_nmls"] = None
    m = RATE.search(flat)
    if m and re.search(r"CONSOLIDATION,?\s+EXTENSION\s+AND\s+MODIFICATION|CONSOLIDATED\s+NOTE", flat, re.I) \
            and not re.search(r"CONSOLIDATED\s+NOTE|NEW\s+NOTE", flat[max(0, m.start() - 400):m.start()], re.I):
        m = None   # a CEMA: this rate may belong to one of the old loans, so leave it to docfacts
    out["interest_rate_if_shown"] = f"{m.group(1)}%" if m else None
    out["loan_type_hint"] = next((h for pat, h in HINTS if pat.search(flat)), None)
    out["saw_nmls"] = bool(re.search(NMLS_WORD, text) or NMLS_FUZZY.search(text))
    out["saw_lender_def"] = bool(LENDER_ANCHOR.search(flat))
    out["saw_broker_anchor"] = any(ANCHORS["broker"].search(ln) for ln in lines)
    out["saw_lo_anchor"] = any(ANCHORS["lo"].search(ln) for ln in lines)
    return out


FORM_FOOTER = re.compile(r"(?i)Page\s+(\d{1,2})\s+of\s+(\d{1,2})\b")


def signature_page(pdf_page: int, text: str) -> int | None:
    """PDF page of the instrument's last page, from a "Form 3033 ... Page x of N" footer on pdf_page.

    Skips the City Register cover page ("PAGE 1 OF 26" counts the whole PDF)."""
    if "COVER PAGE" in text[:800].upper():
        return None
    m = None
    for m in FORM_FOOTER.finditer(text):
        pass
    if not m:
        return None
    x, n = int(m.group(1)), int(m.group(2))
    return pdf_page - x + n if 1 <= x <= n else None


def complete(r: dict, acris_lender: bool = False) -> bool:
    """Enough found to stop OCR'ing more pages."""
    if not (r.get("lender_name") or acris_lender):
        return False
    if r.get("saw_block") or r.get("saw_nmls"):
        return bool(r.get("loan_officer_nmls") or r.get("broker_nmls"))
    return False  # keep looking: the NMLS block may be on a later page


# ---------------------------------------------------------------- fuzzy matching / verification

def key(name: str, person: bool) -> str:
    if person:
        s = re.sub(r"[^A-Z ]", " ", name.upper())
        s = re.sub(r"\b[A-Z]\b", " ", s)  # drop middle initials
        return re.sub(r"\s+", " ", s).strip()
    return lenders.normalize_key(name)


def similarity(a: str, b: str, person: bool = False) -> float:
    ka, kb = key(a, person), key(b, person)
    if not ka or not kb:
        return 0.0
    if person:  # first + last name; middle names and initials ignored
        pa, pb = ka.split(), kb.split()
        ka, kb = f"{pa[0]} {pa[-1]}", f"{pb[0]} {pb[-1]}"
    if ka == kb:
        return 1.0
    r = SequenceMatcher(None, ka, kb).ratio()
    if not person:
        ca, cb = ka.replace(" ", ""), kb.replace(" ", "")
        r = 1.0 if ca == cb else max(r, SequenceMatcher(None, ca, cb).ratio())
    return round(r, 3)


def load_nmls() -> dict[str, dict]:
    out = {}
    if NMLS_DIR.is_dir():
        for f in NMLS_DIR.glob("*.json"):
            try:
                out[f.stem] = json.loads(f.read_text())
            except json.JSONDecodeError:
                pass
    return out


def known_names(nmls_cache: dict, extra: list[str] | None = None) -> dict[str, list[str]]:
    """Names to snap OCR typos to: aliases.json display names, NMLS official names, prior verified names."""
    companies = {v["official_name"] for v in nmls_cache.values() if v.get("official_name") and v.get("type") != "individual"}
    people = {v["official_name"] for v in nmls_cache.values() if v.get("official_name") and v.get("type") == "individual"}
    for section in ("lenders", "brokers"):
        companies |= {name for _, name in lenders.ALIASES.get(section, [])}
    people |= {name for _, name in lenders.ALIASES.get("loan_officers", [])}
    companies |= set(extra or [])
    return {"company": sorted(companies), "person": sorted(people)}


def correct(name: str | None, known: list[str], person: bool, threshold: float = CORRECT_THRESHOLD) -> str | None:
    """Snap an OCR'd name to the closest known spelling when it's close enough."""
    if not name or not known:
        return name
    best = max(known, key=lambda k: similarity(name, k, person))
    return best if similarity(name, best, person) >= threshold else name


def verify(name: str | None, nmls: str | None, cache: dict, person: bool) -> str | None:
    """verified | mismatch | unverified (NMLS ID not in cache) | no_nmls | None (field absent)."""
    if not name and not nmls:
        return None
    if not nmls:
        return "no_nmls"
    entry = cache.get(nmls)
    if not entry or not entry.get("official_name"):
        return "unverified"
    kind = entry.get("type")
    if kind and kind != ("individual" if person else "company"):
        return "mismatch"
    if not name:
        return "verified"  # ID exists; the official name fills the field
    return "verified" if similarity(name, entry["official_name"], person) >= VERIFY_THRESHOLD else "mismatch"


# Notary / license text that OCR runs into a name on the signature page.
PERSON_TAIL = re.compile(r"\s*(?:\b(?:No\.?|Notary|NOTAR\w*|Qualifi\w*|Commission|Lic\w*)\b|\bx\d|\d|[<>|=_#]).*$", re.I)
COMPANY_TAIL = re.compile(r"\s+(?:\(?CFL\b|CFL#|QUALI\w*|NOTARY\w*|Lender\b).*$", re.I)


def clean_person(name: str | None) -> str | None:
    if not name:
        return name
    s = re.sub(r"^\W*\(?Individual\)?\s*:?\s*", "", name, flags=re.I)
    s = PERSON_TAIL.sub("", s)
    s = re.sub(r"(?:\s+[a-z])+$", "", s).strip(" .,;:-")
    # A mixed-case name runs into OCR noise or an ALL-CAPS notary name: keep the mixed-case part
    # ("Sarah Weinstock JESSICA MAZUR", "Joanne Nicolo Ny CONT ean").
    m = re.match(r"^((?:[A-Z][a-z][\w'.-]*\s+){1,3}[A-Z][a-z][\w'-]*)\s+(?:[A-Z]{2,}\b|[A-Z][a-z]?\s+[A-Z]{2,}).*$", s)
    if m:
        s = m.group(1)
    s = re.sub(r"\s+N[Yy]$", "", s)  # trailing state abbreviation from the notary block
    return s if len(s.split()) >= 2 else (name if not PERSON_TAIL.search(name) else (s or None))


def clean_company(name: str | None, known: list[str]) -> str | None:
    """Drop OCR run-on text; if a known lender name starts this one, keep just that name."""
    if not name:
        return name
    s = COMPANY_TAIL.sub("", name)
    if s == name:
        s = name.strip()
    else:
        s = s.strip(" ,;:-_")
    # "East West Bank DENNIS S BERKOWSKY _": a mixed-case name followed by an ALL-CAPS notary name
    m = re.match(r"^(.*?[a-z].*?\b(?:Bank|LLC|Inc\.?|Corp\.?|Corporation|Company|N\.A\.))\s+[A-Z][A-Z .]{3,}[\W_]*$", s)
    if m:
        s = m.group(1)
    key = lenders.normalize_key(s)
    best = None
    for k in known:
        kk = lenders.normalize_key(k)
        if len(kk) >= 6 and key != kk and key.startswith(kk + " ") and (best is None or len(kk) > len(lenders.normalize_key(best))):
            best = k
    return best or s or None


JUNK_COMPANY = re.compile(r"\bno\s+mor\w*\s+broker|\bwas\s+employed\b|\bfees\b|\(m\)|\bany\s+ongoing\b|^\W*age\b", re.I)
JUNK_PERSON = re.compile(r"^\W*NMLS\b|organi[sz]ation|^\W*\(|^\W*(?-i:[a-z])|\b(?:administrator|executor|trustee|attorney|of)\s*$|\badministrator\s+of\b", re.I)


def finalize(r: dict, cache: dict, known: dict, doc_names: list[str] | None = None) -> dict:
    """Fix OCR typos, attach the lender's NMLS when the LOO is the lender, verify every role.

    doc_names are the lender names ACRIS typed in for this document (party 2, not MERS). They're
    clean text, so an OCR'd lender or LOO that is close to one (>= DOC_NAME_THRESHOLD) takes it.
    """
    r = dict(r)
    # Sentences and labels read as names: "No mortgage broker was employed...", "age fees (m) any...",
    # "NMLS 61901", "(Organization): FIRST REPUBLIC BANK".
    if r.get("broker_name") and JUNK_COMPANY.search(r["broker_name"]):
        r["broker_name"] = r["broker_nmls"] = None
    if r.get("loan_officer_name") and JUNK_PERSON.search(r["loan_officer_name"]):
        r["loan_officer_name"] = None
    own = [n for n in (doc_names or []) if n and not lenders.is_mers(n)]
    for f in ("lender_name", "broker_name"):
        r[f] = clean_company(r.get(f), own + list(known["company"]))
    r["loan_officer_name"] = clean_person(r.get("loan_officer_name"))
    for f in ("lender_name", "broker_name"):
        v = correct(r.get(f), own, False, DOC_NAME_THRESHOLD)
        r[f] = v if v in own else correct(v, known["company"], False)
    r["loan_officer_name"] = correct(r.get("loan_officer_name"), known["person"], True)
    if r.get("broker_name") and r.get("lender_name") and similarity(r["broker_name"], r["lender_name"]) >= VERIFY_THRESHOLD:
        r["lender_nmls"] = r.get("lender_nmls") or r.get("broker_nmls")  # the LOO is the lender itself
        r["broker_name"] = r["broker_nmls"] = None
    v = {"lender": verify(r.get("lender_name"), r.get("lender_nmls"), cache, False),
         "broker": verify(r.get("broker_name"), r.get("broker_nmls"), cache, False),
         "lo": verify(r.get("loan_officer_name"), r.get("loan_officer_nmls"), cache, True)}
    for role, (nf, idf) in {"lender": ("lender_name", "lender_nmls"), "broker": ("broker_name", "broker_nmls"),
                            "lo": ("loan_officer_name", "loan_officer_nmls")}.items():
        if v[role] == "verified":
            r[nf] = cache[r[idf]]["official_name"]
    r["verification"] = v
    return r


def needs_claude(r: dict, acris_lender: bool = False) -> list[str]:
    """Reasons a document should go to Claude: a field is missing or failed verification.

    'unverified' (the NMLS ID isn't in data/nmls/ yet) is not a reason: Claude reads the same
    page and can't check NMLS either, so it would cost money without verifying anything.
    """
    why = []
    if not r.get("lender_name") and not acris_lender:  # ACRIS's own party index names the lender on most loans
        why.append("lender not found")
    if (r.get("saw_nmls") or r.get("saw_block")) and not (r.get("loan_officer_name") and r.get("loan_officer_nmls")):
        why.append("loan officer block not parsed")
    if r.get("saw_broker_anchor") and r.get("broker_name") is None and r.get("broker_nmls") and not r.get("lender_nmls"):
        why.append("broker name not parsed")
    for role, status in (r.get("verification") or {}).items():
        if status == "mismatch":
            why.append(f"{role} name doesn't match NMLS record")
    return why
