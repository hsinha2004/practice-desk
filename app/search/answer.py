"""Question answering: split the question, answer each part from evidence, never beyond it.

Structured parts are answered from extracted facts (parties by role, line items, GST registrations):
  "who supplied X"          -> seller block of the invoices whose line items are X (HSN chapter or description)
  "who manufactured X / it" -> the manufacturer named on those bills
  "GSTIN of <role|entity>"  -> the GSTIN printed for that exact party: the seller's block on its bill, or a
                               GST registration whose legal/trade name matches. The seller's GSTIN is never
                               reused for a different manufacturer; no match -> "Not found".
Everything else is answered extractively from the best clause (retrieve.py), with:
  * precedence/conflict detection for durations ("overrides Section 01", different day counts),
  * per-document comparison when the question names document types ("does the notice ... or the agreement"),
  * "Not found in the indexed documents" when the evidence does not cover the question.
No generative model is involved: every sentence of an answer is either quoted or templated from cited facts.
"""
import hashlib
import json
import re
import time

from app import config, db
from app.search import retrieve
from app.search.retrieve import DURATION_RE, concepts, intents

NOT_FOUND = "Not found in the indexed documents."

HSN_CATEGORIES = {
    "steel": ["72", "73"], "iron": ["72", "73"], "metal": ["72", "73", "74", "75", "76", "78", "79", "80", "81"],
    "aluminium": ["76"], "aluminum": ["76"], "copper": ["74"], "timber": ["44"], "wood": ["44"], "lumber": ["44"],
    "plywood": ["44"], "furniture": ["94"], "paper": ["48"], "stationery": ["48", "96"], "footwear": ["64"],
    "shoe": ["64"], "boot": ["64"], "garment": ["61", "62"], "clothing": ["61", "62"], "apparel": ["61", "62"],
    "uniform": ["61", "62"], "plastic": ["39"], "rubber": ["40"], "glass": ["70"], "electronic": ["85"],
    "electrical": ["85"], "cable": ["85"], "machinery": ["84"], "machine": ["84"], "vehicle": ["87"], "chemical": ["28", "29", "38"],
    "medicine": ["30"], "pharmaceutical": ["30"], "cement": ["25"], "fuel": ["27"], "tile": ["69"], "ceramic": ["69"],
}
GENERIC = {"stock", "good", "goods", "item", "items", "material", "materials", "product", "products", "supply", "supplies",
           "thing", "things", "our", "the", "us", "all", "of", "for", "with", "a", "an", "we", "any", "some"}
ROLE_WORDS = [("seller", r"\b(supplier|seller|vendor|distributor)s?\b"), ("manufacturer", r"\b(manufacturer|maker|producer)s?\b"),
              ("buyer", r"\b(buyer|bill[- ]to|billed party|customer)\b"), ("gst_registrant", r"\bregistrant\b")]
PRECEDENCE_RE = re.compile(r"\b(overrides?|supersedes?|prevails? over|takes precedence over|notwithstanding|in place of|replaces?|amends?)\b"
                           r"[^.]*?\b(?:section|clause|schedule)\s+(\d+)", re.I)
DEADLINE_CTX = re.compile(r"\b(within|no later than|must be (?:received|filed|made|submitted)|deadline|time limit|interval)\b", re.I)
NEGATION_RE = re.compile(r"\b(does not|do not|doesn't|is not|not|no)\b", re.I)


# ------------------------------------------------------------------ helpers
def _sing(w):
    return retrieve._singular(w.lower())


def split_questions(q):
    parts = [p.strip() for p in re.split(r"\?+|\n+", q) if p.strip()]
    out = []
    for p in parts:
        sub = re.split(r",\s*(?:and\s+)?(?=(?:who|what|which|when|where|how|does|do|is|are|did)\b)"
                       r"|\s+and\s+(?=(?:who|what|which|when|where|how)\b)", p, flags=re.I)
        out += [s.strip(" ,.") for s in sub if s and s.strip(" ,.")]
    return out or [q.strip()]


def _items(text):
    text = re.sub(r"\b(our|the|us|me|with|all|any|some|of|for|a|an|to)\b", " ", text, flags=re.I)
    parts = [p.strip(" .,") for p in re.split(r",|\band\b|&|/", text, flags=re.I)]
    return [p for p in parts if p and re.search(r"[a-z]", p, re.I)]


def _item_terms(item):
    return [_sing(t) for t in retrieve.tokens(item) if _sing(t) not in GENERIC and t not in GENERIC]


def _line_matches(li, terms):
    cats = sorted({c for t in terms for c in HSN_CATEGORIES.get(t, [])})
    hsn = (li.get("hsn") or "").strip()
    if cats and re.match(r"^\d{4}", hsn):
        return hsn[:2] in cats
    desc = {_sing(t) for t in retrieve.tokens(li.get("description") or "")}
    alts = lambda t: {t} | {_sing(a) for a in retrieve.SYNONYMS.get(t, [])}
    return bool(terms) and all(desc & alts(t) for t in terms)


def _cite(f, ev, label=None):
    if not ev:
        return None
    return {"document_id": f["document_id"], "title": f["title"], "filename": f["filename"], "doc_type": f["doc_type"],
            "page": ev["page"], "bbox": ev.get("bbox"), "text": ev.get("text"), "label": label}


def _same_entity(a, b):
    from app.extract.fields import norm_name
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = set(na.split()), set(nb.split())
    return len(ta & tb) / len(ta | tb) >= 0.8


def _party(f, role):
    return [p for p in f["parties"] if p["role"] == role]


def _gst_value(p):
    g = p.get("gstin")
    return g["value"] if g and g["valid_format"] else None


# ------------------------------------------------------------------ structured intents
WHO_SUPPLIED = re.compile(r"\bwho\s+(?:supplied|supplies|sold|sells|provided|provides|delivered|billed)\s+(?:us\s+|me\s+)?(?:with\s+)?(?P<i>.*)$"
                          r"|\b(?:supplier|vendor|seller)s?\s+(?:of|for)\s+(?P<j>.*)$"
                          r"|\bwhere\s+did\s+(?:we|our\s+\w+)\s+(?:buy|purchase|get|source)\s+(?P<k>.*)$", re.I)
WHO_MADE = re.compile(r"\bwho\s+(?:manufactured|manufactures|made|makes|produced|produces)\s+(?P<i>.*)$"
                      r"|\bmanufacturer\s+(?:of|for)\s+(?P<j>.*)$", re.I)
GSTIN_Q = re.compile(r"\bgstin\b|\bgst\s*(?:no|number|registration|id)\b", re.I)


DIRECTIVE_RE = re.compile(r"^\s*(?:please\s+)?(?:cite|quote|show|include|reference|provide|list|give)\b.*\b(?:cite|citation|source|evidence|separately|registration|bill|page)s?\b", re.I)


def classify_part(text, prev):
    if DIRECTIVE_RE.match(text) and not re.search(r"\?$", text):
        return {"intent": "directive"}
    if GSTIN_Q.search(text):
        r = _classify_gstin(text, prev)
        if r:
            return r
    m = WHO_SUPPLIED.search(text)
    if m:
        items = _items(next(g for g in m.groups() if g is not None))
        if not items or all(re.fullmatch(r"(it|them|these|those|this|that)", i.strip(), re.I) for i in items):
            items = prev.get("items", [])
        return {"intent": "supplier", "items": items}
    m = WHO_MADE.search(text)
    if m:
        raw = next(g for g in m.groups() if g is not None)
        items = _items(raw)
        if not items or all(re.fullmatch(r"(it|them|these|those|this|that)", i.strip(), re.I) for i in items):
            items = prev.get("items", [])
        return {"intent": "manufacturer", "items": items}
    return {"intent": "passage"}


def _classify_gstin(text, prev):
    """'GSTIN ... for the timber supplier' -> role + item; 'GSTIN of Arcbeam Rolling Works' -> entity name."""
    tail = re.split(r"\b(?:for|of|belongs? to|belonging to|registered (?:to|for)|listed for|issued to)\b", text, maxsplit=1, flags=re.I)
    target = tail[1] if len(tail) > 1 else ""
    role = next((r for r, rx in ROLE_WORDS if re.search(rx, target, re.I)), None)
    rest = target
    for _, rx in ROLE_WORDS:
        rest = re.sub(rx, " ", rest, flags=re.I)
    items = _items(rest)
    if role:
        return {"intent": "gstin_role", "role": role, "items": items or prev.get("items", [])}
    if items:
        return {"intent": "gstin_entity", "name": " ".join(items)}
    return None


def _docs_for_items(facts, items):
    """For each item: invoices/credit notes whose line items mostly match it; failing that, any with a matching line item."""
    res = {}
    for item in items:
        terms = _item_terms(item)
        hits = []
        for f in facts:
            if f["doc_type"] not in ("invoice", "credit_note") or not f["line_items"]:
                continue
            m = [li for li in f["line_items"] if _line_matches(li, terms)]
            if m:
                hits.append((f, m))
        # A bill that is mostly this item wins over one with an incidental matching row (steel toe caps on a shoe bill).
        mostly = [(f, m) for f, m in hits if len(m) / len(f["line_items"]) >= 0.5]
        res[item] = {"terms": terms, "hits": mostly or hits}
    return res


def answer_supplier(facts, items, part):
    found = _docs_for_items(facts, items)
    lines, cites, notes = [], [], []
    statuses = []
    for item, r in found.items():
        inv = [(f, m) for f, m in r["hits"] if f["doc_type"] == "invoice"]
        cns = [(f, m) for f, m in r["hits"] if f["doc_type"] == "credit_note"]
        if not inv:
            lines.append(f"{item.capitalize()}: {NOT_FOUND} No ready invoice in this workspace has line items matching '{item}'.")
            statuses.append("not_found")
            continue
        by_seller = {}
        for f, m in inv:
            sellers = _party(f, "seller")
            key = sellers[0]["name"] if sellers else None
            by_seller.setdefault(key, []).append((f, m, sellers[0] if sellers else None))
        segs = []
        for seller, docs in by_seller.items():
            nums = sorted({(f["invoice"] or {}).get("invoice_number", {}).get("value") or f["title"] for f, _, _ in docs})
            share = ", ".join(f"{len(m)} of {len(f['line_items'])} line items" for f, m, _ in docs[:2])
            if seller is None:
                segs.append(f"the seller is not identified on {', '.join(nums)}")
                statuses.append("partial")
                continue
            segs.append(f"{seller} (seller on {', '.join(nums)}; {share} match)")
            for f, m, sp in docs:
                cites.append(_cite(f, sp["evidence"]["name"], f"Seller on {f['title']}"))
                li = m[0]
                cites.append(_cite(f, {"page": li["page"], "bbox": li["bbox"], "text": f"{li.get('sku') or ''} {li['description']} HSN {li.get('hsn') or '-'}".strip()},
                                   "Matching line item"))
                for mp in _party(f, "manufacturer"):
                    if not _same_entity(mp["name"], sp["name"]):
                        notes.append(f"{f['title']} names {mp['name']} as manufacturer, a different party from the seller {sp['name']}.")
            statuses.append("answered")
        if len(by_seller) > 1:
            notes.append(f"More than one seller supplied {item}: each bill is cited separately.")
        for f, m in cns:
            ref = (f["invoice"] or {}).get("original_invoice_ref", {}).get("value")
            notes.append(f"{f['title']} credits {len(m)} matching line item(s)" + (f" against original invoice {ref}" if ref else "") + "; it is a return, not a supply.")
            cites.append(_cite(f, (f["invoice"] or {}).get("original_invoice_ref", {}).get("evidence") or _party(f, "seller")[0]["evidence"]["name"], "Credit note"))
        lines.append(f"{item.capitalize()}: " + "; ".join(segs) + ".")
    status = "answered" if all(s == "answered" for s in statuses) else ("not_found" if all(s == "not_found" for s in statuses) else "partial")
    return {"status": status, "answer": " ".join(lines), "citations": [c for c in cites if c], "notes": notes,
            "resolved": {"items": items, "sellers": sorted({k for r in found.values() for f, _ in r["hits"] for k in [(_party(f, 'seller') or [{'name': None}])[0]['name']] if k})}}


def answer_manufacturer(facts, items):
    found = _docs_for_items(facts, items)
    lines, cites, notes, statuses, makers = [], [], [], [], []
    for item, r in found.items():
        inv = [f for f, _ in r["hits"] if f["doc_type"] == "invoice"]
        if not inv:
            lines.append(f"{item.capitalize()}: {NOT_FOUND} No ready invoice lists '{item}', so no manufacturer can be identified.")
            statuses.append("not_found")
            continue
        segs = []
        for f in inv:
            mps = _party(f, "manufacturer")
            sellers = _party(f, "seller")
            if not mps:
                segs.append(f"{f['title']} does not name a manufacturer ({NOT_FOUND[:-1]})")
                statuses.append("not_found")
                continue
            for mp in mps:
                same = sellers and _same_entity(mp["name"], sellers[0]["name"])
                segs.append(f"{mp['name']} (named as manufacturer on {f['title']}" + ("; same legal name as the seller" if same else
                            f"; the seller {sellers[0]['name']} is a different party" if sellers else "") + ")")
                cites.append(_cite(f, mp["evidence"]["name"], f"Manufacturer named on {f['title']}"))
                makers.append(mp["name"])
                statuses.append("answered")
        lines.append(f"{item.capitalize()}: " + "; ".join(segs) + ".")
    status = "answered" if statuses and all(s == "answered" for s in statuses) else ("not_found" if all(s == "not_found" for s in statuses) else "partial")
    return {"status": status, "answer": " ".join(lines), "citations": [c for c in cites if c], "notes": notes,
            "resolved": {"items": items, "manufacturers": sorted(set(makers))}}


def _registrations_for(facts, name):
    out = []
    for f in facts:
        for p in f["parties"]:
            if p["role"] == "gst_registrant" and (_same_entity(p["name"], name) or any(_same_entity(a, name) for a in p["aliases"])):
                out.append((f, p))
    return out


def _gstin_sources(facts, name):
    """Every place a GSTIN is printed for exactly this legal entity: registrations first, then seller blocks."""
    src = [(f, p, "GST registration") for f, p in _registrations_for(facts, name) if p.get("gstin")]
    for f in facts:
        for role, how in (("seller", "seller block of the bill"), ("buyer", "bill-to block of the bill")):
            for p in _party(f, role):
                if _same_entity(p["name"], name) and p.get("gstin"):
                    src.append((f, p, how))
    return src


def _gstin_lines(name, sources, role_label):
    vals = {}
    cites = []
    for f, p, how in sources:
        g = p["gstin"]
        vals.setdefault(g["value"] if g["valid_format"] else f"'{g['printed_as']}' (not a valid GSTIN format)", []).append(f"{how} in {f['title']}")
        cites.append(_cite(f, p["evidence"].get("gstin") or p["evidence"]["name"], f"GSTIN for {name} ({how})"))
    text = f"GSTIN of {role_label} {name}: " + "; ".join(f"{v} ({', '.join(sorted(set(w)))})" for v, w in vals.items()) + "."
    notes = []
    if len(vals) > 1:
        notes.append(f"Conflict: different GSTINs are printed for {name}; all sources are cited, none was chosen.")
    return text, cites, notes


def answer_gstin_role(facts, role, items):
    lines, cites, notes, statuses = [], [], [], []
    found = _docs_for_items(facts, items) if items else {}
    if role in ("seller", "manufacturer", "buyer") and not items:
        return {"status": "not_found", "answer": f"Which goods or which document? Name the item (e.g. 'the steel supplier') so the right bill can be used. {NOT_FOUND}",
                "citations": [], "notes": []}
    for item, r in found.items():
        inv = [f for f, _ in r["hits"] if f["doc_type"] == "invoice"]
        if not inv:
            lines.append(f"{item.capitalize()}: {NOT_FOUND} No ready invoice lists '{item}'.")
            statuses.append("not_found")
            continue
        for f in inv:
            if role == "seller" or role == "buyer":
                for p in _party(f, role):
                    if p.get("gstin"):
                        src = [(f, p, "seller block of the bill" if role == "seller" else "bill-to block of the bill")]
                        if role == "seller":
                            src += [(g, q, "GST registration") for g, q in _registrations_for(facts, p["name"]) if q.get("gstin")]
                        t, c, n = _gstin_lines(p["name"], src, "the " + ("seller" if role == "seller" else "bill-to party"))
                        lines.append(t)
                        cites += c
                        notes += n
                        statuses.append("answered" if p["gstin"]["valid_format"] else "partial")
                    else:
                        lines.append(f"{p['name']}: {NOT_FOUND} No GSTIN is printed for this {role} on {f['title']}.")
                        statuses.append("not_found")
            else:  # manufacturer / registrant
                sellers = _party(f, "seller")
                for mp in _party(f, "manufacturer") or [None]:
                    if mp is None:
                        lines.append(f"{f['title']} does not name a manufacturer, so no manufacturer GSTIN can be given. {NOT_FOUND}")
                        statuses.append("not_found")
                        continue
                    src = _gstin_sources(facts, mp["name"])
                    if src:
                        t, c, n = _gstin_lines(mp["name"], src, "the manufacturer")
                        lines.append(t)
                        cites += c
                        notes += n
                        statuses.append("answered")
                    else:
                        lines.append(f"GSTIN of the manufacturer {mp['name']}: {NOT_FOUND} No GST registration or bill in this workspace lists a GSTIN for {mp['name']}.")
                        statuses.append("not_found")
                    for sp in sellers:
                        if not _same_entity(sp["name"], mp["name"]) and sp.get("gstin"):
                            notes.append(f"The GSTIN {sp['gstin']['printed_as']} on {f['title']} belongs to the seller {sp['name']}, not to the manufacturer {mp['name']}; it was not reused.")
    status = "answered" if statuses and all(s == "answered" for s in statuses) else ("not_found" if not statuses or all(s == "not_found" for s in statuses) else "partial")
    return {"status": status, "answer": " ".join(lines) or NOT_FOUND, "citations": [c for c in cites if c], "notes": notes}


def _norm(s):
    return " ".join(re.findall(r"[a-z0-9]+", (s or "").lower()))


def _gstin_from_tables(conn, ws, name, document_id):
    """Every table row (e.g. a register's Counterparty | GSTIN columns) that names this party and prints a GSTIN in that row."""
    words = re.findall(r"[a-z0-9]+", name.lower())
    if not words:
        return {}
    sql = """SELECT c.*, d.title AS doc_title, d.filename, d.doc_type FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid
             JOIN documents d ON d.id = c.document_id
             WHERE chunks_fts MATCH ? AND c.kind = 'table_row' AND c.workspace_id = ? AND c.firm_id = ? AND d.status = 'ready'"""
    args = ['"' + " ".join(words) + '"', ws["id"], ws["firm_id"]]
    if document_id:
        sql += " AND c.document_id = ?"
        args.append(document_id)
    found = {}
    for r in db.rows(conn, sql + " ORDER BY c.document_id, c.ord", *args):
        if f" {_norm(name)} " in f" {_norm(r['body'])} ":
            for g in retrieve.GSTIN_RE.findall(r["body"]):
                found.setdefault(g, []).append(dict(r, bbox=json.loads(r["bbox_json"])))
    return found


def answer_gstin_entity(facts, name, conn=None, ws=None, document_id=None):
    src = _gstin_sources(facts, name)
    if src:
        t, c, n = _gstin_lines(src[0][1]["name"], src, "")
        valid = any(p["gstin"]["valid_format"] for _, p, _ in src)
        if not valid:
            n.append(f"No valid 15-character GSTIN is printed for {src[0][1]['name']}; the value in its GSTIN field is shown as printed.")
        return {"status": "answered" if valid else "partial", "answer": t.replace("GSTIN of  ", "GSTIN of "), "citations": c, "notes": n}
    rows = _gstin_from_tables(conn, ws, name, document_id) if conn is not None else {}
    if rows:
        lines, cites = [], []
        for g, ps in rows.items():
            p = ps[0]
            lines.append(f"{g} ({p['doc_title']}, p.{p['page']}, {len(ps)} row{'s' if len(ps) > 1 else ''})")
            cites.append({"document_id": p["document_id"], "title": p["doc_title"], "filename": p["filename"], "doc_type": p["doc_type"],
                          "page": p["page"], "bbox": p["bbox"], "text": p["body"], "label": f"Row naming {name}"})
        if len(rows) == 1:
            return {"status": "answered", "answer": f"GSTIN listed for {name}, in the same table row: {lines[0]}.", "citations": cites, "notes": []}
        return {"status": "partial", "citations": cites[:8],
                "answer": f"No single GSTIN: the rows that name {name} list {len(rows)} different GSTINs: " + "; ".join(lines) + ".",
                "notes": [f"Different GSTINs are listed for {name} in different rows; each is cited, none was chosen."]}
    return {"status": "not_found", "answer": f"{NOT_FOUND} No GST registration, bill or register row in this workspace prints a GSTIN for '{name}'.",
            "citations": [], "notes": []}


# ------------------------------------------------------------------ passage answers
def _durations(text):
    return [m.group(0) for m in DURATION_RE.finditer(text)]


def _evidence(conn, p, sent, rank):
    ctx = retrieve.context_for(conn, p)
    return {"rank": rank, "document_id": p["document_id"], "title": p["doc_title"], "filename": p["filename"], "doc_type": p["doc_type"],
            "page": p["page"], "section": p["section"], "heading": p["heading"], "kind": p["kind"], "passage": p["text"],
            "answer_sentence": sent["text"] if sent else None, "bbox": (sent or {}).get("bbox") or p["bbox"],
            "passage_bbox": p["bbox"], "score": p["score"], "coverage": p["coverage"], "matched_terms": p["matched"], "context": ctx}


def answer_passage(conn, ws, text, document_id, carried):
    r = retrieve.search(conn, ws, text, document_id, extra_concepts=carried)
    cs, its, named = r["concepts"], set(r.get("intents", [])), r.get("named_types", [])
    ps = r["passages"]
    strong = [c for c in cs if not c["weak"] and not c.get("carried")]
    if len(named) >= 2 and re.search(r"\bor\b|\bcompare|\bversus\b|\bvs\.?\b|\bdiffer", text, re.I):  # "does the notice state X, or does the agreement supply it?"
        return _compare_documents(conn, ws, text, document_id, carried, named, r)
    need = 0.6 if len(strong) >= 3 else 0.5
    best = ps[0] if ps else None
    if not best or best["strong_coverage"] < need:
        miss = [m for m in r["missing"]]
        why = f" No indexed document mentions: {', '.join(miss)}." if miss else " The closest passages do not cover the question."
        return {"status": "not_found", "answer": NOT_FOUND + why, "citations": [], "notes": [],
                "evidence": [_evidence(conn, p, None, i + 1) for i, p in enumerate(ps[:2])] if ps else [], "evidence_insufficient": True}
    i_s = retrieve.best_sentence(best, cs, its)
    sent = i_s[1] if i_s else None
    answer = sent["text"] if sent else best["body"][:400]
    nxt = best["sentences"][i_s[0] + 1] if i_s and i_s[0] + 1 < len(best["sentences"]) else None
    if nxt and not nxt.get("boiler") and PRECEDENCE_RE.search(nxt["text"]):
        answer += " " + nxt["text"]
    if sent and retrieve.LABEL_SENT.match(sent["text"]):
        answer = "; ".join([answer] + _other_fields(best, sent, strong))
    where = f"{best['doc_title']}, p.{best['page']}" + (f", {best['heading']}" if best["heading"] else "")
    out = {"status": "answered", "answer": f"{answer} ({where})", "citations": [], "notes": [],
           "evidence": [_evidence(conn, p, (retrieve.best_sentence(p, cs, its) or (None, None))[1], i + 1) for i, p in enumerate(ps[:5])]}
    out["citations"] = [{"document_id": best["document_id"], "title": best["doc_title"], "filename": best["filename"], "doc_type": best["doc_type"],
                         "page": best["page"], "bbox": (sent or {}).get("bbox") or best["bbox"], "text": answer, "label": best["heading"] or best["section"]}]
    if best["kind"] == "field" and not document_id:  # "What is the total amount due?" with several bills in the workspace
        rivals = dict.fromkeys(p["doc_title"] for p in ps[1:6] if p["kind"] == "field" and p["heading"] == best["heading"]
                               and p["document_id"] != best["document_id"] and best["score"] - p["score"] < 0.05)
        if rivals:
            out["notes"].append(f"Other documents match this question about as well: {', '.join(rivals)}. "
                                "Name the document, or ask from its page, to pick one.")
    if best["kind"] == "table_row" and LIST_Q.search(text):
        word, rows = _matching_rows(conn, best, strong)
        if len(rows) > 1:
            out["answer"] = f"{len(rows)} rows of the table in {best['doc_title']} contain '{word}': " + " | ".join(
                f"{r['body']} (p.{r['page']})" for r in rows) + "."
            out["citations"] = [{"document_id": best["document_id"], "title": best["doc_title"], "filename": best["filename"],
                                 "doc_type": best["doc_type"], "page": r["page"], "bbox": json.loads(r["bbox_json"]), "text": r["body"],
                                 "label": best["heading"]} for r in rows]
    if "duration" in its:
        out["conflicts"] = _duration_conflicts(best, answer, ps, cs, its)
        if out["conflicts"]:
            out["notes"].append(_conflict_note(best, out["conflicts"]))
    return out


LIST_Q = re.compile(r"^\s*(which|list|show)\b|^\s*what (are|were)\b|\b(all|every)\b", re.I)


def _matching_rows(conn, best, strong):
    """'Which records are pending?': every row of the chosen row's table that has the most selective question word
    the chosen row matched. Returns (word, rows); one row when no question word narrows the table to a short list."""
    rows = db.rows(conn, "SELECT page, body, bbox_json FROM chunks WHERE document_id=? AND kind='table_row' AND heading IS ? ORDER BY ord",
                   best["document_id"], best["heading"])

    def has(c, body):
        return bool({retrieve._root(a) for a in c["alts"]} & {retrieve._root(t) for t in retrieve.tokens(body)})
    pick = None
    for c in strong:
        if has(c, best["body"]):
            n = [r for r in rows if has(c, r["body"])]
            if pick is None or len(n) < len(pick[1]):
                pick = (c["key"], n)
    if not pick or len(pick[1]) >= len(rows) or len(pick[1]) > 25:
        return None, []
    return pick


def _other_fields(passage, sent, strong):
    """Up to two more 'Label: value' lines of the same form that carry question words the chosen line lacks."""
    def roots(text):
        return {retrieve._root(t) for t in retrieve.tokens(text)}
    have = roots(sent["text"])
    want = [c for c in strong if not {retrieve._root(a) for a in c["alts"]} & have]
    out = []
    for s in passage["sentences"]:
        if s is sent or s.get("boiler") or not retrieve.LABEL_SENT.match(s["text"]):
            continue
        r = roots(s["text"])
        hit = [c for c in want if {retrieve._root(a) for a in c["alts"]} & r]
        if hit:
            out.append(s["text"])
            want = [c for c in want if c not in hit]
        if len(out) == 2 or not want:
            break
    return out


def _duration_conflicts(best, answer, ps, cs, its):
    primary = set(_durations(answer))
    if not primary:
        return []
    m = PRECEDENCE_RE.search(" ".join(s["text"] for s in best["sentences"]))
    overridden = m.group(2).lstrip("0") if m else None
    out = []
    for p in ps[1:10]:
        if p["strong_coverage"] < 0.4 or p["chunk_id"] == best["chunk_id"]:
            continue
        i_s = retrieve.best_sentence(p, cs, its)
        if not i_s or not DEADLINE_CTX.search(i_s[1]["text"]):
            continue
        vals = set(_durations(i_s[1]["text"])) - primary
        if not vals:
            continue
        sec_no = re.match(r"\s*(\d+)", (p["heading"] or p["section"] or "")) or re.match(r"\s*(\d+)", p["section"] or "")
        sec = sec_no.group(1).lstrip("0") if sec_no else None
        relation = "overridden" if overridden and sec == overridden else "different_value"
        out.append({"value": sorted(vals)[0], "document_id": p["document_id"], "title": p["doc_title"], "page": p["page"],
                    "heading": p["heading"], "section": p["section"], "text": i_s[1]["text"], "bbox": i_s[1].get("bbox") or p["bbox"],
                    "relation": relation})
    seen, uniq = set(), []
    for c in out:
        k = (c["document_id"], c["page"], c["value"])
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq[:4]


def _conflict_note(best, conflicts):
    over = [c for c in conflicts if c["relation"] == "overridden"]
    other = [c for c in conflicts if c["relation"] != "overridden"]
    bits = []
    if over:
        bits.append("The cited clause states that it overrides " + ", ".join(f"{c['heading'] or c['section']} (p.{c['page']}: {c['value']})" for c in over)
                    + "; the overridden rule is shown so the precedence can be checked.")
    if other:
        bits.append("Other passages give a different period: " + "; ".join(f"{c['value']} in {c['heading'] or c['section']} (p.{c['page']})" for c in other)
                    + ". Read their scope before relying on either; the documents do not state that these prevail.")
    return " ".join(bits)


def _compare_documents(conn, ws, text, document_id, carried, named, base):
    cs, its = base["concepts"], set(base.get("intents", []))
    own = [c for c in cs if not c.get("carried")] or cs
    lines, cites, evidence = [], [], []
    for dt in named:
        ps = [p for p in base["passages"] if p["doc_type"] == dt]
        if not ps:
            label = dt.replace("_", " ")
            lines.append(f"The {label}: {NOT_FOUND} No ready {label} in this workspace matches the question.")
            continue
        p = ps[0]
        i_s = retrieve.best_sentence(p, own, its | {"duration"})
        s = i_s[1] if i_s else None
        st = s["text"] if s else p["body"][:300]
        nxt = p["sentences"][i_s[0] + 1] if i_s and i_s[0] + 1 < len(p["sentences"]) else None
        others = [rx for t, rx in retrieve.DOC_TYPE_WORDS if t in named and t != dt]
        if nxt and not nxt.get("boiler") and any(re.search(rx, nxt["text"], re.I) for rx in others):
            st += " " + nxt["text"]  # e.g. "... Consult the applicable schedule in the signed service agreement."
        durs = _durations(st)
        label = p["doc_title"]
        if durs:
            lines.append(f"{label} states {', '.join(durs)}: \"{st}\" (p.{p['page']}{', ' + p['heading'] if p['heading'] else ''}).")
        elif NEGATION_RE.search(st):
            lines.append(f"{label} does not state it: \"{st}\" (p.{p['page']}).")
        else:
            lines.append(f"{label}: \"{st}\" (p.{p['page']}).")
        cites.append({"document_id": p["document_id"], "title": p["doc_title"], "filename": p["filename"], "doc_type": p["doc_type"],
                      "page": p["page"], "bbox": (s or {}).get("bbox") or p["bbox"], "text": st, "label": p["heading"] or p["section"]})
        evidence.append(_evidence(conn, p, s, len(evidence) + 1))
    status = "answered" if cites else "not_found"
    return {"status": status, "answer": " ".join(lines), "citations": cites, "notes": [], "evidence": evidence}


# ------------------------------------------------------------------ entry point + cache
def _load_facts(conn, ws, document_id):
    sql = """SELECT f.data_json FROM facts f JOIN documents d ON d.id = f.document_id
             WHERE f.workspace_id = ? AND f.firm_id = ? AND d.status = 'ready'"""
    args = [ws["id"], ws["firm_id"]]
    if document_id:
        sql += " AND f.document_id = ?"
        args.append(document_id)
    return [json.loads(r["data_json"]) for r in db.rows(conn, sql, *args)]


def compute(conn, ws, question, document_id=None):
    facts = _load_facts(conn, ws, document_id)
    parts, prev, carried = [], {}, None
    for text in split_questions(question):
        kind = classify_part(text, prev)
        if kind["intent"] == "directive":
            parts.append({"question": text, "intent": "directive", "status": "noted", "citations": [], "notes": [],
                          "answer": "Instruction noted: each answer part above carries its own citations, one per source document."})
            continue
        if kind["intent"] == "supplier":
            res = answer_supplier(facts, kind["items"], text)
        elif kind["intent"] == "manufacturer":
            res = answer_manufacturer(facts, kind["items"])
        elif kind["intent"] == "gstin_role":
            res = answer_gstin_role(facts, kind["role"], kind["items"])
        elif kind["intent"] == "gstin_entity":
            res = answer_gstin_entity(facts, kind["name"], conn, ws, document_id)
        else:
            needs_carry = bool(re.search(r"\b(it|its|they|them|this|that|those|these)\b", text, re.I)) and carried
            res = answer_passage(conn, ws, text, document_id, carried if needs_carry else None)
        if kind.get("items"):
            prev = {"items": kind["items"]}
        if kind["intent"] == "passage":
            carried = [c for c in concepts(text) if not c["weak"]] or carried
        parts.append({"question": text, "intent": kind["intent"], **res})
    statuses = {p["status"] for p in parts if p["status"] != "noted"} or {"answered"}
    overall = "answered" if statuses == {"answered"} else ("not_found" if statuses == {"not_found"} else "partial")
    evidence = []
    for p in parts:
        evidence += p.pop("evidence", [])
    return {"question": question, "status": overall, "parts": parts,
            "summary": " ".join(p["answer"] for p in parts), "evidence": evidence[:8],
            "method": "extractive: structured facts + clause-level BM25 with re-ranking; no generative model"}


def normalise(q):
    return re.sub(r"\s+", " ", q.strip().lower()).rstrip(" ?.!")


def cache_key(ws, question, document_id, index_version):
    raw = json.dumps([ws["firm_id"], ws["id"], normalise(question), document_id or "*", index_version,
                      config.PIPELINE_VERSION, config.ANSWER_VERSION])
    return hashlib.sha256(raw.encode()).hexdigest()


def ask(conn, ws, question, document_id=None):
    """Answer with reuse: identical (firm, workspace, question, scope, index version, model versions) -> cached."""
    t0 = time.perf_counter()
    version = db.row(conn, "SELECT index_version FROM workspaces WHERE id=?", ws["id"])["index_version"]
    key = cache_key(ws, question, document_id, version)
    now = db.now()
    hit = db.row(conn, "SELECT response_json, created_at, hits FROM query_cache WHERE key=? AND workspace_id=? AND created_at > ?",
                 key, ws["id"], now - config.CACHE_TTL_SECONDS)
    if hit:
        conn.execute("UPDATE query_cache SET hits = hits + 1, last_hit_at = ? WHERE key=?", (now, key))
        res = json.loads(hit["response_json"])
        res["cache"] = {"hit": True, "key": key[:16], "index_version": version, "age_seconds": round(now - hit["created_at"], 1),
                        "hits": hit["hits"] + 1, "ttl_seconds": config.CACHE_TTL_SECONDS}
    else:
        res = compute(conn, ws, question, document_id)
        with db.tx(conn):
            conn.execute("""INSERT OR REPLACE INTO query_cache (key, firm_id, workspace_id, index_version, created_at, last_hit_at, hits, response_json)
                            VALUES (?,?,?,?,?,?,0,?)""", (key, ws["firm_id"], ws["id"], version, now, now, json.dumps(res)))
            n = db.row(conn, "SELECT COUNT(*) AS n FROM query_cache")["n"]
            if n > config.CACHE_MAX_ENTRIES:
                conn.execute("DELETE FROM query_cache WHERE key IN (SELECT key FROM query_cache ORDER BY last_hit_at LIMIT ?)",
                             (n - config.CACHE_MAX_ENTRIES,))
        res["cache"] = {"hit": False, "key": key[:16], "index_version": version, "age_seconds": 0, "hits": 0,
                        "ttl_seconds": config.CACHE_TTL_SECONDS}
    ms = (time.perf_counter() - t0) * 1000
    res["latency_ms"] = round(ms, 1)
    cur = conn.execute("INSERT INTO query_log (workspace_id, at, ms, cache_hit) VALUES (?,?,?,?)", (ws["id"], now, ms, int(bool(hit))))
    if cur.lastrowid % 1000 == 0:  # keep the latency log bounded (metrics read the last 500 rows)
        conn.execute("DELETE FROM query_log WHERE id <= ?", (cur.lastrowid - 10000,))
    res["scope"] = scope(conn, ws, document_id)
    return res


def scope(conn, ws, document_id=None):
    """Computed fresh on every request (never cached): which documents were and were not searched."""
    docs = db.rows(conn, "SELECT id, title, filename, status FROM documents WHERE workspace_id=? AND firm_id=?", ws["id"], ws["firm_id"])
    if document_id:
        docs = [d for d in docs if d["id"] == document_id]
    ready = [d for d in docs if d["status"] == "ready"]
    pending = [d for d in docs if d["status"] in ("queued", "processing")]
    failed = [d for d in docs if d["status"] == "failed"]
    note = f"Searched {len(ready)} ready document(s)."
    if pending:
        note += f" {len(pending)} document(s) still processing are not included yet; results may change when they are ready."
    if failed:
        note += f" {len(failed)} failed document(s) are excluded."
    return {"workspace_id": ws["id"], "document_id": document_id, "ready": len(ready), "processing": len(pending), "failed": len(failed),
            "searched": [{"id": d["id"], "title": d["title"] or d["filename"]} for d in ready], "note": note}
