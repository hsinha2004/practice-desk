"""Extraction JSON -> search chunks + structured facts.

Chunk granularity is the clause / line / row, never the page or the whole document:
  clause     numbered (sub)section text, e.g. "13.2 Operative requirement" with its parent "13. Schedule C ..."
  block      unnumbered text block (notes, letters, cover sheets)
  table_row  one table row rendered as "Header: value; ..." with the table's caption as heading
  field      a party / invoice summary produced by extraction (seller, bill-to, manufacturer, GSTIN, totals)
  annotation a legible handwritten note (flagged for review); illegible regions are never indexed

Boilerplate: a sentence (digits ignored) that appears in 3+ chunks of the same document is moved to a
low-weight "boiler" column. Long templated agreements repeat the same paragraphs in every section;
without this, a query matches the template text everywhere and the one operative clause drowns.
"""
import re
from collections import Counter

from app.extract.layout import union

SECTION_RE = re.compile(r"^\s*(\d{1,2})\.\s+[A-Z]|^\s*(section|article|schedule|annex(ure)?)\s+[\dA-Z]+\b", re.I)
CLAUSE_RE = re.compile(r"^\s*(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)\s+\S")
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"(])")
LABEL_LINE = re.compile(r"^[A-Z][\w ./()'&-]{0,40}:\s+\S")  # "Delay: 2 hours 45 minutes", "Effective from: 01 April 2026"
# A sentence that points at another section ("This rule overrides the standard deadline in Section 01") describes that
# section's subject, so it is indexed with the low-weight text: it must not make this clause match "standard deadline".
XREF_RE = re.compile(r"\b(overrides?|supersedes?|prevails? over|takes precedence over|in place of|replaces?|amends?)\b[^.]*?"
                     r"\b(?:section|clause|schedule)\s+\d+", re.I)
MAX_WORDS = 110


def _norm_sentence(s):
    return re.sub(r"[^a-z]+", " ", re.sub(r"\d+", "#", s.lower())).strip()


def _sentences(lines):
    """Split line text into sentences; each sentence gets the union bbox of the lines it spans.
    A "Label: value" line is a sentence of its own, so a form field is quoted and boxed alone."""
    groups, cur = [], []
    for ln in lines:
        if LABEL_LINE.match(ln["text"]):
            if cur:
                groups.append(cur)
            groups.append([ln])
            cur = []
        else:
            cur.append(ln)
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        text, spans = "", []
        for ln in g:
            if text:
                text += " "
            spans.append((len(text), len(text) + len(ln["text"]), ln["bbox"]))
            text += ln["text"]
        pos = 0
        for part in SENT_SPLIT.split(text):
            start = text.find(part, pos)
            end = start + len(part)
            pos = end
            boxes = [b for s, e, b in spans if s < end and e > start and b]
            if part.strip():
                out.append({"text": part.strip(), "bbox": union(boxes) if boxes else None, "xref": bool(XREF_RE.search(part))})
    return out


def _is_heading_line(t):
    t = t.strip()
    return bool(SECTION_RE.match(t) or CLAUSE_RE.match(t)) and len(t.split()) <= 12 and not t.endswith(".")


def build_chunks(extraction):
    title = extraction.get("title") or ""
    raw = []  # (page, kind, section, heading, lines, bbox_override)
    section = None
    for p in extraction["pages"]:
        cur = None
        for b in p["blocks"]:
            if b["type"] == "table":
                cur = None
                caption = section or title
                hdr = [h["text"] for h in b["header"]]
                for r in b["rows"]:
                    cells = [c["text"] for c in r["cells"]]
                    if not any(cells) or "[illegible]" in " ".join(cells) and sum(bool(c) for c in cells) <= 1:
                        continue
                    body = "; ".join(f"{h}: {c}" for h, c in zip(hdr, cells) if c)
                    raw.append({"page": p["page"], "kind": "table_row", "section": caption, "heading": " | ".join(hdr),
                                "sentences": [{"text": body, "bbox": r["bbox"]}], "bbox": r["bbox"]})
                continue
            for ln in b["lines"]:
                t = ln["text"].strip()
                if not t:
                    continue
                if _is_heading_line(t):
                    if SECTION_RE.match(t) and not CLAUSE_RE.match(t):
                        section = t
                        cur = {"page": p["page"], "kind": "clause", "section": section, "heading": t, "lines": [], "numbered": True}
                    else:
                        cur = {"page": p["page"], "kind": "clause", "section": section or title, "heading": t, "lines": [], "numbered": True}
                    raw.append(cur)
                    continue
                if cur is None or (not cur.get("numbered") and cur.get("block") != b["id"]) or cur["page"] != p["page"]:
                    cur = {"page": p["page"], "kind": "clause" if section else "block", "section": section or title,
                           "heading": None, "lines": [], "block": b["id"], "numbered": False}
                    raw.append(cur)
                cur["lines"].append(ln)
            if cur is not None and not cur.get("numbered"):
                cur = None
    chunks = []
    for r in raw:
        if "lines" in r:
            if not r["lines"] and not r["heading"]:
                continue
            sents = _sentences(r["lines"]) if r["lines"] else []
            # split oversized chunks on sentence boundaries, keeping the heading on every part
            part, words = [], 0
            groups = []
            for s in sents:
                n = len(s["text"].split())
                if part and words + n > MAX_WORDS:
                    groups.append(part)
                    part, words = [], 0
                part.append(s)
                words += n
            groups.append(part)
            for g in groups:
                boxes = [s["bbox"] for s in g if s["bbox"]]
                if not g and not r["heading"]:
                    continue
                chunks.append({"page": r["page"], "kind": r["kind"], "section": r["section"], "heading": r["heading"],
                               "sentences": g, "bbox": union(boxes) if boxes else None})
        else:
            chunks.append(r)
    chunks = [c for c in chunks if c["sentences"]]  # bare headings live on as the "section" of their clauses
    _mark_boilerplate(chunks)
    chunks += _field_chunks(extraction)
    for i, c in enumerate(chunks):
        c["ord"] = i
    return chunks


def _mark_boilerplate(chunks):
    seen = Counter()
    for i, c in enumerate(chunks):
        if c["kind"] in ("table_row",):
            continue
        for n in {_norm_sentence(s["text"]) for s in c["sentences"]}:
            if len(n.split()) >= 5:
                seen[n] += 1
    head_seen = Counter(_norm_sentence(c["heading"] or "") for c in chunks if c["kind"] == "clause")
    for c in chunks:
        for s in c["sentences"]:
            s["boiler"] = c["kind"] != "table_row" and seen[_norm_sentence(s["text"])] >= 3
        h = c.get("heading") or ""
        c["heading_boiler"] = c["kind"] == "clause" and head_seen[_norm_sentence(h)] >= 3


def _field_chunks(ex):
    out = []
    role_label = {"seller": "Seller / supplier (billed from)", "buyer": "Buyer (bill to)", "consignee": "Consignee (ship to)",
                  "manufacturer": "Manufacturer named on the document", "gst_registrant": "GST registrant",
                  "carrier": "Carrier"}
    for pt in ex.get("parties", []):
        ev = pt["evidence"]["name"]
        bits = [f'{role_label.get(pt["role"], pt["role"])}: {pt["name"]}.']
        if pt["aliases"]:
            bits.append(f'Trade name / alias: {", ".join(pt["aliases"])}.')
        if pt.get("gstin"):
            bits.append(f'GSTIN listed: {pt["gstin"]["printed_as"]}' + ("" if pt["gstin"]["valid_format"] else " (not a valid GSTIN format)") + ".")
        boxes = [e["bbox"] for e in pt["evidence"].values() if e and e.get("bbox") and e["page"] == ev["page"]]
        out.append({"page": ev["page"], "kind": "field", "section": ex.get("title"), "heading": role_label.get(pt["role"], pt["role"]),
                    "sentences": [{"text": " ".join(bits), "bbox": union(boxes) if boxes else ev["bbox"], "boiler": False}],
                    "bbox": union(boxes) if boxes else ev["bbox"], "heading_boiler": False})
    inv = ex.get("invoice")
    if inv:
        t = inv["total"]
        num = inv["invoice_number"].get("value")
        txt = f'{ex.get("doc_type_label", "Invoice")} {num or "(number not found)"}'
        if inv["date"].get("value"):
            txt += f', dated {inv["date"]["value"]}'
        if inv["vendor"].get("value"):
            txt += f', from {inv["vendor"]["value"]}'
        if inv["bill_to"].get("value"):
            txt += f', billed to {inv["bill_to"]["value"]}'
        if t.get("value") is not None:
            txt += f'. {t["label"]}: {inv["currency"].get("value") or ""} {t["printed_as"]}'
        if inv["original_invoice_ref"].get("value"):
            txt += f'. References original invoice {inv["original_invoice_ref"]["value"]}'
        goods = list(dict.fromkeys(it["description"].split(" / ")[0].strip() for it in inv["line_items"] if it.get("description")))
        if goods:  # so "the steel invoice" finds the bill whose rows are steel
            txt += ". Goods: " + ", ".join(goods[:6]) + (f" and {len(goods) - 6} more" if len(goods) > 6 else "")
        rec = inv["reconciliation"]
        txt += f'. Reconciliation: {rec["status"].replace("_", " ")} ({rec["rows"]} line items, sum {rec["sum_of_rows"] or 0:,.2f})'
        txt += "".join(f'; {c["check"]}: computed {c["computed"]:,.2f}, printed {c["printed"]:,.2f}, difference {c["difference"]:+,.2f}'
                       for c in rec["checks"] if c["status"] == "mismatch") + "."
        ev = t.get("evidence") or inv["invoice_number"].get("evidence") or {"page": 1, "bbox": None}
        out.append({"page": ev["page"], "kind": "field", "section": ex.get("title"), "heading": "Invoice summary",
                    "sentences": [{"text": txt, "bbox": ev["bbox"], "boiler": False}], "bbox": ev["bbox"], "heading_boiler": False})
    for f in ex.get("review_flags", []):
        if f["type"] in ("handwritten", "low_confidence") and f.get("text"):
            out.append({"page": f["page"], "kind": "annotation", "section": ex.get("title"), "heading": "Handwritten / flagged note",
                        "sentences": [{"text": f'Note flagged for review ({f["type"].replace("_", " ")}): {f["text"]}', "bbox": f["bbox"], "boiler": False}],
                        "bbox": f["bbox"], "heading_boiler": False})
    return out


def build_facts(doc, ex):
    inv = ex.get("invoice")
    facts = {"document_id": doc["id"], "filename": doc["filename"], "title": ex.get("title"), "doc_type": ex["doc_type"],
             "doc_type_label": ex.get("doc_type_label"), "page_count": ex["page_count"], "parties": ex.get("parties", []),
             "invoice": None, "line_items": []}
    if inv:
        facts["invoice"] = {k: inv[k] for k in ("invoice_number", "date", "currency", "vendor", "bill_to", "total", "subtotal", "original_invoice_ref")}
        facts["invoice"]["reconciliation_status"] = inv["reconciliation"]["status"]
        facts["line_items"] = [{k: it[k] for k in ("line_no", "page", "bbox", "sku", "description", "hsn", "quantity", "uom", "unit_price", "amount")}
                               for it in inv["line_items"]]
    return facts
