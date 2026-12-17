"""Document-level understanding on top of the page layout: type, parties by role, invoice fields,
line items, totals and reconciliation. Every value carries a citation (page + bbox + exact text).

Rules that matter for accountants:
  * missing is not zero: an absent value is None with status "missing";
  * printed totals are never corrected: a mismatch with the extracted rows is reported as a warning;
  * roles are kept apart: seller (supplier / billed from), buyer (bill to), consignee (ship to),
    manufacturer, and GST registrant are separate parties, each with its own evidence.
"""
import re
from collections import Counter
from datetime import date

import statistics

from app.extract.layout import is_numeric, union

GSTIN_RE = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9])\b")
MONEY_RE = re.compile(r"\(?-?(?:\d{1,3}(?:,\d{2,3})+|\d+)\.\d{2}\)?|\(?-?\d{1,3}(?:,\d{2,3})+\)?")
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
DATE_TEXT = re.compile(r"\b(\d{1,2})[\s\-/.]+(jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec)[a-z]*[\s\-/.,]+(\d{4})\b", re.I)
DATE_NUM = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})\b")
DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")

ROLE_HEADINGS = [
    ("seller", re.compile(r"\b(supplier|billed from|seller|vendor|sold by)\b", re.I)),
    ("buyer", re.compile(r"\b(bill(ed)? to|buyer|customer|sold to|invoice to)\b", re.I)),
    ("consignee", re.compile(r"\b(ship(ped)? to|consignee|deliver(y)? to)\b", re.I)),
    ("gst_registrant", re.compile(r"\b(registrant|taxpayer details)\b", re.I)),
]
INLINE_ROLES = [
    ("manufacturer", re.compile(r"^\s*(?:manufacturer|manufactured by|made by|mfr\.?)\s*[:\-]\s*(.+)$", re.I)),
    ("carrier", re.compile(r"^\s*carrier\s*[:\-]\s*(.+)$", re.I)),
]
LEGAL_SUFFIX = re.compile(r"\b(pvt|private|ltd|limited|llp|inc|co|company|corp|corporation)\b\.?", re.I)

COLUMN_KEYS = [  # checked in this order; first match wins for a header cell
    ("hsn", re.compile(r"\bhsn\b|\bsac\b", re.I)),
    ("sku", re.compile(r"\bsku\b|\bitem (code|no)\b|\bpart no\b|^code$", re.I)),
    ("unit_price", re.compile(r"\brate\b|unit price|\bprice\b|unit cost", re.I)),
    ("tax_rate", re.compile(r"^(gst|igst|cgst|vat|tax)\s*%?$|tax rate", re.I)),
    ("qty", re.compile(r"\bqty\b|quantit|\bunits?\b|\bnos\b", re.I)),
    ("amount", re.compile(r"amount|taxable|\btotal\b|\bvalue\b|\bnet\b", re.I)),
    ("description", re.compile(r"descr|particular|\bitems?\b|goods|service|product|details", re.I)),
]
TOTAL_LABELS = [
    ("page_subtotal", re.compile(r"page\s+sub-?\s?total", re.I)),
    ("subtotal", re.compile(r"\bsub-?\s?total\b|net taxable value|\btaxable value\b|total before tax", re.I)),
    ("total", re.compile(r"amount due|grand total|total amount|invoice total|balance due|printed total|total payable|amount payable|^\s*total\b", re.I)),
    ("tax", re.compile(r"^\s*(igst|cgst|sgst|utgst|gst|vat|tax|cess)\b", re.I)),
    ("charge", re.compile(r"^\s*(?:(?:handling|freight|shipping|carriage|delivery|packing|packaging|insurance|service)(?:\s+(?:charges?|fees?|costs?))?|round(?:ing)?[\s-]?off|discount)\s*(?:\(.*\))?\s*$", re.I)),
]
STRONG_TOTAL = re.compile(r"amount due|grand total|balance due|total payable|amount payable|printed total", re.I)


def norm_name(s):
    s = LEGAL_SUFFIX.sub(" ", s.lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def money(s):
    s = s.strip()
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-") or "(-" in s
    v = float(re.sub(r"[^\d.]", "", s) or "nan")
    return -v if neg else v


def cite(page, item, text=None):
    return {"page": page, "bbox": [round(v, 2) for v in item["bbox"]] if item.get("bbox") else None,
            "text": text if text is not None else item.get("text"), "ref": item.get("id")}


def _lines(pages):
    """(page_no, line) for every text line and table row, in reading order."""
    for p in pages:
        for b in p["blocks"]:
            if b["type"] == "text":
                for ln in b["lines"]:
                    yield p["page"], ln, b
            else:
                for r in b["rows"]:
                    yield p["page"], {"id": r["id"], "bbox": r["bbox"], "text": "  ".join(c["text"] for c in r["cells"] if c["text"])}, b


# ---------------------------------------------------------------- document type
DOC_TYPES = ["credit_note", "gst_registration", "register", "invoice", "agreement", "notice", "receiving_record"]
DOC_LABELS = {"credit_note": "Credit note", "gst_registration": "GST registration", "register": "Register / ledger export",
              "invoice": "Invoice", "agreement": "Agreement", "notice": "Notice", "receiving_record": "Receiving record",
              "other": "Document"}


TITLE_KEYS = [("credit_note", r"credit note"), ("gst_registration", r"registration (record|certificate)|gst registration"),
              ("register", r"\bregister\b"), ("agreement", r"\bagreement\b"), ("notice", r"\bnotice\b"),
              ("receiving_record", r"receiving|goods received|receipt log"), ("invoice", r"\binvoice\b|\bbill\b")]


def classify(pages):
    lines = [ln["text"] for b in pages[0]["blocks"] if b["type"] == "text" for ln in b["lines"]]
    title = next((t for t in lines if len(t.strip()) > 3), "").lower()
    head = pages[0]["transcription"][:400].lower()
    first = pages[0]["transcription"][:4000].lower()
    body = " ".join(p["transcription"].lower() for p in pages[:3])
    s = {
        "credit_note": 2 * ("credit note" in head) + ("credit note" in first),
        "gst_registration": 2 * bool(re.search(r"registration (record|certificate)", head)) + bool(re.search(r"registrant|gstin", first)),
        "register": 2 * bool(re.search(r"\bregister\b", head) and re.search(r"records? \d+ to \d+|per tax line|tax line", body)),
        "invoice": 2 * bool(re.search(r"\b(tax )?invoice\b", head)) + bool(re.search(r"amount due|grand total|invoice total|printed total|bill to", first)),
        "agreement": 2 * bool(re.search(r"\bagreement\b|\bcontract\b", head)) + bool(re.search(r"the parties agree", body)),
        "notice": 2 * bool(re.search(r"\bnotice\b", head)),
        "receiving_record": 2 * bool(re.search(r"receiving|goods received|receipt log", head)),
    }
    hit = next((k for k, rx in TITLE_KEYS if re.search(rx, title)), None)
    if hit:
        s[hit] += 4  # the document's own title is the strongest signal
    best = max(DOC_TYPES, key=lambda k: (s[k], -DOC_TYPES.index(k)))
    return (best if s[best] >= 2 else "other"), s


# ---------------------------------------------------------------- parties
def _label_value(text):
    m = re.match(r"^\s*([A-Za-z][A-Za-z ./&()-]{1,40}?)\s*:\s*(.+?)\s*$", text)
    return (m.group(1).strip().lower(), m.group(2).strip()) if m else (None, None)


def _heading_like(t):
    return len(t.split()) <= 6 and ":" not in t and not re.search(r"\d", t)


def extract_parties(pages):
    """Geometric party extraction: a role heading (SUPPLIER, BILL TO, SHIP TO, REGISTRANT ...) owns the
    segments below it, inside its own column (up to the next segment to its right on the heading row).
    Works for stacked boxes, side-by-side boxes, and label-above-value layouts alike."""
    parties = []
    for p in pages:
        segs = {s["id"]: s for s in p["segments"] if s["text"] != "[illegible]"}
        if not segs:
            continue
        table_segs = {i for b in p["blocks"] if b["type"] == "table"
                      for i in [x for h in b["header"] for x in h["seg_ids"]] + [x for r in b["rows"] for c in r["cells"] for x in c["seg_ids"]]}
        rows = [sorted((segs[i] for i in r["seg_ids"] if i in segs), key=lambda s: s["bbox"][0]) for r in p["rows"]]
        rows = [r for r in rows if r]
        hs = statistics.median(s["bbox"][3] - s["bbox"][1] for s in segs.values())
        for ri, row in enumerate(rows):
            for si, seg in enumerate(row):
                t = seg["text"].strip()
                role = next((r for r, rx in ROLE_HEADINGS if rx.search(t)), None) if _heading_like(t) else None
                if not role:
                    continue
                x0 = seg["bbox"][0] - hs
                x1 = row[si + 1]["bbox"][0] - hs / 2 if si + 1 < len(row) else 1e9
                body, prev_bottom = [], seg["bbox"][3]
                for r2 in rows[ri + 1:ri + 12]:
                    cand = [s for s in r2 if s["bbox"][0] >= x0 and (s["bbox"][0] + s["bbox"][2]) / 2 < x1]
                    if not cand:
                        continue
                    if cand[0]["bbox"][1] - prev_bottom > 2.5 * hs or any(c["id"] in table_segs for c in cand):
                        break
                    txt = "  ".join(c["text"].strip() for c in cand)
                    if _heading_like(txt) and (txt.isupper() or any(rx.search(txt) for _, rx in ROLE_HEADINGS)):
                        break
                    body.append({"text": txt, "bbox": union(c["bbox"] for c in cand), "id": cand[0]["id"]})
                    prev_bottom = max(c["bbox"][3] for c in cand)
                party = _party_from_lines(role, p["page"], {"text": t, "bbox": seg["bbox"], "id": seg["id"]}, body)
                if party:
                    parties.append(party)
        for seg in segs.values():
            for r, rx in INLINE_ROLES:
                m = rx.match(seg["text"])
                if m:
                    parties.append({"role": r, "name": m.group(1).strip(), "aliases": [], "gstin": None,
                                    "evidence": {"name": cite(p["page"], seg)}, "heading": None})
    # de-duplicate: same role + same normalised name -> keep first, note the other pages
    out, seen = [], {}
    for pt in parties:
        key = (pt["role"], norm_name(pt["name"]))
        if key in seen:
            seen[key].setdefault("also_on_pages", []).append(pt["evidence"]["name"]["page"])
            if not seen[key]["gstin"] and pt["gstin"]:
                seen[key]["gstin"] = pt["gstin"]
                seen[key]["evidence"]["gstin"] = pt["evidence"]["gstin"]
            continue
        seen[key] = pt
        out.append(pt)
    for pt in out:
        if "also_on_pages" in pt:
            pt["also_on_pages"] = sorted(set(pt["also_on_pages"]) - {pt["evidence"]["name"]["page"]})
    return out


def _party_from_lines(role, page, head_line, lines):
    name = name_line = gstin = gstin_line = None
    aliases = []
    gstin_raw = None
    for ln in lines:
        label, value = _label_value(ln["text"])
        if label:
            if label in ("legal name", "name", "company", "company name", "registered name", "supplier", "vendor"):
                if not name:
                    name, name_line = value, ln
            elif label in ("trade name", "brand", "also known as"):
                aliases.append(value)
            elif "gst" in label:
                gstin_raw, gstin_line = value, ln
        elif not name and not GSTIN_RE.search(ln["text"]) and not is_numeric(ln["text"]) and len(ln["text"]) <= 60:
            name, name_line = ln["text"].strip(), ln
        if not gstin_raw and GSTIN_RE.search(ln["text"]):
            gstin_raw, gstin_line = GSTIN_RE.search(ln["text"]).group(1), ln
    if not name:
        return None
    ev = {"heading": cite(page, head_line), "name": cite(page, name_line)}
    if gstin_raw:
        m = GSTIN_RE.search(gstin_raw.replace(" ", ""))
        gstin = {"value": m.group(1) if m else gstin_raw, "valid_format": bool(m), "printed_as": gstin_raw}
        ev["gstin"] = cite(page, gstin_line)
    return {"role": role, "name": name, "aliases": aliases, "gstin": gstin, "evidence": ev, "heading": head_line["text"]}


# ---------------------------------------------------------------- invoice
def _first(pages, rx, group=1, exclude=None, max_page=None):
    for pg, ln, _ in _lines(pages):
        if max_page and pg > max_page:
            break
        if exclude and exclude.search(ln["text"]):
            continue
        m = rx.search(ln["text"])
        if m:
            return m.group(group), pg, ln
    return None, None, None


NUM_LABEL = re.compile(r"\b(?:invoice|bill|document|doc|credit note|debit note)\s*(?:no\.?|number|#|num)\s*[:.]?\s*([A-Z0-9][A-Z0-9/\-]{2,30})", re.I)
NUM_TITLE = re.compile(r"^\s*(?:tax\s+)?(?:invoice|bill|credit note)\s*[:#]?\s*([A-Z]{1,8}[-/]?[A-Z0-9/\-]*\d[A-Z0-9/\-]*)\b", re.I)
NUM_EXCLUDE = re.compile(r"\b(po|purchase order|original|ack|delivery note|manifest|accounts ref|reference)\b", re.I)


def _parse_date(text):
    m = DATE_TEXT.search(text)
    if m:
        d, mon, y = int(m.group(1)), MONTHS[m.group(2).lower()[:3]], int(m.group(3))
        return _safe_date(y, mon, d), m.group(0), None
    m = DATE_ISO.search(text)
    if m:
        return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3))), m.group(0), None
    m = DATE_NUM.search(text)
    if m:
        return _safe_date(int(m.group(3)), int(m.group(2)), int(m.group(1))), m.group(0), "numeric date read as DD/MM/YYYY"
    return None, None, None


def _safe_date(y, m, d):
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def _missing():
    return {"value": None, "status": "missing"}


def _field(value, page, ln, **extra):
    return {"value": value, "status": "found", "evidence": cite(page, ln), **extra}


def _qty(text):
    m = re.match(r"^\s*(-?\d+(?:[.,]\d+)?)\s*([A-Za-z]{1,8})?\s*$", text or "")
    if not m:
        return None, None
    return float(m.group(1).replace(",", "")), (m.group(2).upper() if m.group(2) else None)


def _num(text):
    t = (text or "").strip().rstrip("%")
    if not t or not re.search(r"\d", t):
        return None
    m = MONEY_RE.search(t) or re.search(r"-?\d+(?:\.\d+)?", t)
    return money(m.group(0)) if m else None


def _map_columns(header):
    keys = {}
    for i, h in enumerate(header):
        for key, rx in COLUMN_KEYS:
            if rx.search(h["text"]) and key not in keys:
                keys[key] = i
                break
    return keys


def extract_line_items(pages):
    items, tables = [], []
    for p in pages:
        for b in p["blocks"]:
            if b["type"] != "table":
                continue
            cols = _map_columns(b["header"])
            if "description" not in cols or not ({"amount", "unit_price"} & cols.keys()):
                continue
            tables.append({"page": p["page"], "table_id": b["id"], "columns": {k: b["header"][i]["text"] for k, i in cols.items()}})
            for r in b["rows"]:
                cell = {k: r["cells"][i] for k, i in cols.items()}
                desc = cell["description"]["text"]
                if not desc and not cell.get("amount", {}).get("text"):
                    continue
                if any(rx.search(desc) for _, rx in TOTAL_LABELS):
                    continue  # a totals/tax row that sits inside the table grid
                qty, uom = _qty(cell["qty"]["text"]) if "qty" in cell else (None, None)
                it = {
                    "line_no": len(items) + 1, "page": p["page"], "row_id": r["id"], "bbox": r["bbox"],
                    "sku": cell["sku"]["text"] or None if "sku" in cell else None,
                    "description": desc or None,
                    "hsn": cell["hsn"]["text"] or None if "hsn" in cell else None,
                    "quantity": qty, "uom": uom,
                    "unit_price": _num(cell["unit_price"]["text"]) if "unit_price" in cell else None,
                    "tax_rate_percent": _num(cell["tax_rate"]["text"]) if "tax_rate" in cell else None,
                    "amount": _num(cell["amount"]["text"]) if "amount" in cell else None,
                    "min_confidence": min([c["conf"] for c in r["cells"] if c["conf"] is not None] or [1.0]),
                    "cells": {k: {"text": c["text"], "bbox": c["bbox"]} for k, c in cell.items()},
                    "warnings": [],
                }
                if it["quantity"] is None and it["unit_price"] is None and it["amount"] is None:
                    continue  # caption or section row, not a line item
                it["missing"] = [k for k in ("description", "quantity", "unit_price", "amount") if it[k] is None]
                printed = {k: cell.get("qty" if k == "quantity" else k, {}).get("text") for k in it["missing"]}
                blank = [k for k in it["missing"] if not printed[k]]
                if blank:
                    it["warnings"].append(f"{', '.join(blank).replace('_', ' ')} not printed in this row: left empty (null), not zero")
                for k in it["missing"]:
                    if printed[k]:
                        it["warnings"].append(f"{k.replace('_', ' ')} reads '{printed[k]}', which is not a number: left empty (null), not zero; "
                                              "verify against the page image")
                if it["quantity"] is not None and it["unit_price"] is not None and it["amount"] is not None:
                    exp = round(it["quantity"] * it["unit_price"], 2)
                    if abs(exp - it["amount"]) > max(0.01, abs(it["amount"]) * 0.0005):
                        it["warnings"].append(f"quantity x unit price = {exp:,.2f} but the row amount is {it['amount']:,.2f}")
                if it["min_confidence"] < 0.85:
                    it["warnings"].append(f"low OCR confidence ({it['min_confidence']:.2f}) in this row: verify against the page image")
                items.append(it)
            _flag_odd_codes([it for it in items if it["page"] == p["page"] and it["min_confidence"] < 1.0])
    return items, tables


def _flag_odd_codes(rows):
    """OCR rows only: a SKU whose shape (letters/digits/dashes) differs from most of its column's is a likely misread
    (CT-003 read as CT-03), even when the engine was confident about it."""
    shape = {id(it): re.sub(r"\d", "9", re.sub(r"[A-Za-z]", "A", it["sku"])) for it in rows if it["sku"]}
    if len(shape) < 4:
        return
    common, n = Counter(shape.values()).most_common(1)[0]
    if n < 0.6 * len(shape):
        return
    for it in rows:
        if it["sku"] and shape[id(it)] != common:
            it["warnings"].append(f"SKU '{it['sku']}' does not match the pattern of the other SKUs in this table: possible OCR misread, "
                                  "verify against the page image")


def extract_totals(pages, item_rows=()):
    found = {"page_subtotal": [], "subtotal": [], "total": [], "tax": [], "charge": []}
    seen = set()
    item_segs = {sid for p in pages for b in p["blocks"] if b["type"] == "table" for r in b["rows"]
                 if r["id"] in item_rows for c in r["cells"] for sid in c["seg_ids"]}
    for p in pages:
        for row in p["rows"]:
            if row["seg_ids"] and all(s in item_segs for s in row["seg_ids"]):
                continue  # a line item row, not a total
            text = row["text"]
            ms = list(MONEY_RE.finditer(text))
            if not ms:
                continue
            m = ms[-1] if not text.lower().startswith("page subtotal") else ms[0]
            label = text[:m.start()].strip(" :.-")
            label = re.sub(r"\b(INR|Rs\.?|USD|EUR|GBP|₹|\$)\s*$", "", label, flags=re.I).strip(" :.-")
            if not label or len(label) > 70:
                continue
            for kind, rx in TOTAL_LABELS:
                if rx.search(label):
                    key = (kind, label.lower(), m.group(0), p["page"])
                    if key not in seen:
                        seen.add(key)
                        found[kind].append({"label": label, "value": money(m.group(0)), "printed_as": m.group(0),
                                            "evidence": cite(p["page"], row, text)})
                    break
    return found


def extract_invoice(pages, parties, doc_type):
    inv = {}
    num, pg, ln = _first(pages, NUM_LABEL, exclude=NUM_EXCLUDE, max_page=2)
    if not num:
        num, pg, ln = _first(pages, NUM_TITLE, max_page=1)
    inv["invoice_number"] = _field(num, pg, ln) if num else _missing()
    ref, rpg, rln = _first(pages, re.compile(r"original invoice[^:]*:\s*([A-Z0-9][A-Z0-9/\-]+)", re.I), max_page=1)
    inv["original_invoice_ref"] = _field(ref, rpg, rln) if (ref and doc_type == "credit_note" and not ref.upper().startswith("PO")) else _missing()
    d = None
    for pg, ln, _ in _lines(pages[:1]):
        iso, raw, note = _parse_date(ln["text"])
        if iso and (d is None or re.search(r"date", ln["text"], re.I)):
            d = (iso, raw, note, pg, ln)
            if re.search(r"date", ln["text"], re.I):
                break
    inv["date"] = _field(d[0], d[3], d[4], printed_as=d[1], **({"assumption": d[2]} if d[2] else {})) if d else _missing()
    cur, cpg, cln = _first(pages, re.compile(r"currency\s*[:]\s*([A-Z]{3})", re.I), max_page=1)
    if not cur:
        cur, cpg, cln = _first(pages, re.compile(r"\b(INR|USD|EUR|GBP|AED|SGD|AUD|CAD)\b"), max_page=1)
    if not cur:
        sym, cpg, cln = _first(pages, re.compile(r"(₹|Rs\.)"), max_page=1)
        cur = "INR" if sym else None
    inv["currency"] = _field(cur.upper(), cpg, cln) if cur else _missing()
    seller = next((p for p in parties if p["role"] == "seller"), None)
    buyer = next((p for p in parties if p["role"] == "buyer"), None)
    inv["vendor"] = {"value": seller["name"], "status": "found", "evidence": seller["evidence"]["name"]} if seller else _missing()
    inv["bill_to"] = {"value": buyer["name"], "status": "found", "evidence": buyer["evidence"]["name"]} if buyer else _missing()
    items, tables = extract_line_items(pages)
    inv["line_items"] = items
    inv["line_item_tables"] = tables
    t = extract_totals(pages, {i["row_id"] for i in items})
    inv["page_subtotals"] = t["page_subtotal"]
    inv["subtotal"] = {**t["subtotal"][-1], "status": "found"} if t["subtotal"] else _missing()
    strong = [x for x in t["total"] if STRONG_TOTAL.search(x["label"])]
    tot = (strong or t["total"])
    inv["total"] = {**tot[-1], "status": "found"} if tot else _missing()
    inv["taxes"] = t["tax"]
    inv["charges"] = t["charge"]
    inv["reconciliation"] = reconcile(inv)
    return inv


def reconcile(inv):
    items = inv["line_items"]
    amounts = [i["amount"] for i in items]
    missing = sum(a is None for a in amounts)
    rows_sum = round(sum(a for a in amounts if a is not None), 2) if items else None
    checks = []

    def check(name, computed, printed, explain):
        diff = round(printed - computed, 2)
        ok = abs(diff) <= 0.01
        checks.append({"check": name, "computed": computed, "printed": printed, "difference": diff,
                       "status": "match" if ok else "mismatch", "explanation": explain})

    for ps in inv["page_subtotals"]:
        page_sum = round(sum(i["amount"] or 0 for i in items if i["page"] == ps["evidence"]["page"]), 2)
        check(f"page {ps['evidence']['page']} rows vs printed page subtotal", page_sum, ps["value"],
              "page subtotals are checked against that page's rows only and never used as the invoice total")
    sub = inv["subtotal"].get("value")
    if rows_sum is not None and sub is not None:
        check("sum of line items vs printed subtotal", rows_sum, sub, "subtotal should equal the sum of row amounts")
    total = inv["total"].get("value")
    taxes = round(sum(x["value"] for x in inv["taxes"]), 2)
    charges = round(sum(x["value"] for x in inv["charges"]), 2)
    base = sub if sub is not None else rows_sum
    if total is not None and base is not None:
        parts = ["subtotal" if sub is not None else "sum of line items"] + (["taxes"] if inv["taxes"] else []) + (["other charges"] if inv["charges"] else [])
        check(" + ".join(parts) + " vs printed total", round(base + taxes + charges, 2), total,
              "the printed total is reported as printed; any difference is surfaced, not corrected")
    if not items:
        status = "no_line_items"
    elif missing:
        status = "incomplete"
    elif total is None:
        status = "no_printed_total"
    else:
        status = "mismatch" if any(c["status"] == "mismatch" for c in checks) else "reconciled"
    return {"status": status, "rows": len(items), "rows_with_missing_amount": missing, "sum_of_rows": rows_sum,
            "taxes": taxes if inv["taxes"] else None, "other_charges": charges if inv["charges"] else None, "checks": checks}


# ---------------------------------------------------------------- document assembly
def analyse_document(pages):
    doc_type, scores = classify(pages)
    parties = extract_parties(pages)
    out = {"doc_type": doc_type, "doc_type_label": DOC_LABELS[doc_type], "doc_type_scores": scores, "parties": parties,
           "invoice": None, "warnings": []}
    if doc_type in ("invoice", "credit_note"):
        inv = extract_invoice(pages, parties, doc_type)
        out["invoice"] = inv
        for c in inv["reconciliation"]["checks"]:
            if c["status"] == "mismatch":
                out["warnings"].append({"type": "total_mismatch", "severity": "high",
                                        "message": f"{c['check']}: computed {c['computed']:,.2f}, printed {c['printed']:,.2f} "
                                                   f"(difference {c['difference']:+,.2f}). Reported as printed; not corrected."})
        for it in inv["line_items"]:
            for w in it["warnings"]:
                out["warnings"].append({"type": "row_check", "severity": "medium", "message": f"line {it['line_no']} (page {it['page']}): {w}"})
        for k in ("invoice_number", "date", "currency", "vendor", "total"):
            if inv[k]["status"] == "missing":
                out["warnings"].append({"type": "missing_field", "severity": "medium", "message": f"{k.replace('_', ' ')} not found in the document"})
    for pt in parties:
        g = pt.get("gstin")
        if g and not g["valid_format"]:
            out["warnings"].append({"type": "gstin_format", "severity": "low",
                                    "message": f"'{g['printed_as']}' is labelled as a GSTIN for {pt['name']} ({pt['role']}) but does not match the 15-character GSTIN format"})
    flags = [f for p in pages for f in p["flags"]]
    for i, f in enumerate(flags):
        f["id"] = f"flag-{i + 1}"
    out["review_flags"] = flags
    by = {}
    for f in flags:
        by[f["type"]] = by.get(f["type"], 0) + 1
    if by:
        out["warnings"].append({"type": "review_regions", "severity": "medium",
                                "message": "regions flagged for human review: " + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in sorted(by.items()))})
    for p in pages:
        if p["rotation_applied"]:
            out["warnings"].append({"type": "rotation", "severity": "info", "message": f"page {p['page']} was rotated {p['rotation_applied']}° clockwise before OCR"})
        if p["ocr_mean_confidence"] is not None and p["ocr_mean_confidence"] < 0.85:
            out["warnings"].append({"type": "ocr_quality", "severity": "medium", "message": f"page {p['page']}: mean OCR confidence {p['ocr_mean_confidence']:.2f}"})
    out["title"] = make_title(pages, doc_type, out)
    return out


def make_title(pages, doc_type, out):
    inv = out.get("invoice")
    if inv:
        num = inv["invoice_number"].get("value")
        vendor = inv["vendor"].get("value")
        return " · ".join(x for x in [DOC_LABELS[doc_type] + (f" {num}" if num else ""), vendor] if x)
    for b in pages[0]["blocks"]:
        if b["type"] == "text":
            for ln in b["lines"]:
                if len(ln["text"].strip()) > 3 and "[illegible]" not in ln["text"]:
                    return ln["text"].strip()[:90]
    return DOC_LABELS[doc_type]
