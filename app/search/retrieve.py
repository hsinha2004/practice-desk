"""Passage retrieval over clause/row/field chunks of Ready documents in one client workspace.

1. Candidates: SQLite FTS5 BM25 (porter stemming) with column weights heading 3.0, body 1.0, boiler 0.1.
   The SQL always filters firm_id + workspace_id and joins documents.status = 'ready'.
2. Re-rank: concept coverage (each query concept may be matched by a synonym), adjacent-word phrase
   matches, intent signals (a duration for "deadline" questions, a GSTIN for "GSTIN" questions, money for
   "total" questions) and the document type the question names ("notice", "agreement", "invoice").
3. Honest no-answer: if the best passage covers too few of the question's concepts, the caller answers
   "Not found in the indexed documents" and lists the concepts no document mentions.
"""
import json
import re

from app import db

STOP = set("""a an the of to for in on at by with from and or is are was were be been being it its this that these those
what which who whom whose when where why how do does did our ours us we you your their there here as any all list show
tell me please give about into than then also not no can could should would may might shall will must has have had
one ones some such each per vs versus""".split())
WEAK = set("state states stated say says said mention mentions mentioned supply supplies supplied provide provides provided "
           "different document documents listed give gives exact separately cite cites".split())
SYNONYMS = {
    "claim": ["claim", "remedy", "request"], "remedy": ["remedy", "claim"],
    "deadline": ["deadline", "within", "interval", "limit", "due"], "due": ["due", "deadline", "within"],
    "delay": ["delay", "delayed", "late", "lateness"], "late": ["late", "delay", "delayed"],
    "temperature": ["temperature", "cold", "chilled", "refrigerated"], "cold": ["cold", "temperature", "chilled"],
    "supplier": ["supplier", "seller", "vendor", "billed"], "seller": ["seller", "supplier", "vendor"],
    "vendor": ["vendor", "supplier", "seller"], "manufacturer": ["manufacturer", "manufactured", "maker"],
    "gstin": ["gstin", "gst"], "shoe": ["shoe", "shoes", "footwear", "boot", "boots"],
    "invoice": ["invoice", "bill"], "bill": ["bill", "invoice"], "total": ["total", "amount"],
    "agreement": ["agreement", "contract"], "contract": ["contract", "agreement"],
    "shipment": ["shipment", "consignment", "delivery"], "cancel": ["cancel", "cancellation", "terminate", "termination"],
}
DURATION_RE = re.compile(r"\b\d+[\s-]*(?:calendar|business|working|clear)?[\s-]*(?:day|week|month|hour|year)s?\b", re.I)
MONEY_RE = re.compile(r"\b\d{1,3}(?:,\d{2,3})+(?:\.\d{2})?\b|\b\d+\.\d{2}\b")
GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
DATE_RE = re.compile(rf"\b\d{{1,2}}[ /.-](?:\d{{1,2}}|{_MONTH})[ /.-]\d{{2,4}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b{_MONTH} \d{{1,2}},? \d{{4}}\b", re.I)
INTENT_PHRASES = re.compile(r"\bhow (long|many|much)\b|\bby when\b", re.I)  # carry the intent, not a topic
LABEL_SENT = re.compile(r"^([A-Z][\w ./()'&-]{0,40}):\s+(\S.*)$")
DOC_TYPE_WORDS = [("notice", r"\bnotices?\b"), ("agreement", r"\bagreements?\b|\bcontracts?\b"),
                  ("credit_note", r"\bcredit notes?\b"), ("gst_registration", r"\bregistration (record|certificate)s?\b"),
                  ("register", r"\bregisters?\b"), ("receiving_record", r"\breceiving (log|record|register)s?\b|\bpacket\b"),
                  ("invoice", r"\binvoices?\b|\bbills?\b")]


def tokens(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def _singular(w):
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("ses", "xes", "ches", "shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def concepts(question):
    """Query concepts: [{"key", "alts", "weak"}], de-duplicated, stop words removed."""
    out, seen = [], set()
    for t in tokens(INTENT_PHRASES.sub(" ", question)):
        if t in STOP or len(t) < 2:
            continue
        s = _singular(t)
        if s in seen:
            continue
        seen.add(s)
        alts = SYNONYMS.get(s) or SYNONYMS.get(t) or [t]
        alts = sorted(set(alts) | {t, s})
        out.append({"key": s, "alts": alts, "weak": t in WEAK or s in WEAK})
    return out


def intents(question):
    q = question.lower()
    found = set()
    if re.search(r"\b(deadline|how long|time limit|within|by when|how many days|due date|filing interval|period)\b", q):
        found.add("duration")
    if re.search(r"\bgstin\b|\bgst (no|number)\b|\bgst registration (no|number)\b", q):
        found.add("gstin")
    if re.search(r"\b(when (did|was|were|does|do|is)|what date|which date|date of|effective (from|date)|takes? effect|took effect)\b", q) \
            and "duration" not in found:
        found.add("date")
    if re.search(r"\b(total|amount|how much|value|sum)\b", q):
        found.add("money")
    return found


def doc_types_named(question):
    q = question.lower()
    named = []
    for dt, rx in DOC_TYPE_WORDS:
        if re.search(rx, q):
            named.append(dt)
            q = re.sub(rx, " ", q)  # "credit note" must not also count as "notice"... nor "bill" twice
    return named


def _fts_or(cs):
    groups = []
    for c in cs:
        groups.append("(" + " OR ".join(f'"{a}"' for a in c["alts"]) + ")")
    return " OR ".join(groups)


def search(conn, ws, question, document_id=None, limit=8, extra_concepts=None):
    cs = concepts(question)
    if extra_concepts:
        keys = {c["key"] for c in cs}
        cs += [dict(c, carried=True) for c in extra_concepts if c["key"] not in keys]
    if not cs:
        return {"concepts": [], "passages": [], "missing": []}
    its = intents(question)
    named = doc_types_named(question)
    where = "c.workspace_id = ? AND c.firm_id = ? AND d.status = 'ready'"
    args = [ws["id"], ws["firm_id"]]
    if document_id:
        where += " AND c.document_id = ?"
        args.append(document_id)
    sql = f"""SELECT c.*, bm25(chunks_fts, 3.0, 1.0, 0.1) AS bm, d.title AS doc_title, d.filename, d.doc_type
              FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid JOIN documents d ON d.id = c.document_id
              WHERE chunks_fts MATCH ? AND {where} ORDER BY bm LIMIT 80"""
    cands = db.rows(conn, sql, _fts_or(cs), *args)
    # which concepts appear anywhere in this workspace's ready documents (for honest "not found" reporting)
    missing = []
    for c in cs:
        if c["weak"] or c.get("carried"):
            continue
        hit = db.row(conn, f"""SELECT 1 AS ok FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid
                               JOIN documents d ON d.id = c.document_id
                               WHERE chunks_fts MATCH ? AND {where} LIMIT 1""",
                     "{heading body} : (" + " OR ".join(f'"{a}"' for a in c["alts"]) + ")", *args)
        if not hit:
            missing.append(c["key"])
    if not cands:
        return {"concepts": cs, "passages": [], "missing": missing, "intents": sorted(its), "named_types": named}
    ids = [c["id"] for c in cands]
    marks = ",".join("?" * len(ids))
    cover = {}
    for c in cs:
        q = "{heading body} : (" + " OR ".join(f'"{a}"' for a in c["alts"]) + ")"
        for r in db.rows(conn, f"SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? AND rowid IN ({marks})", q, *ids):
            cover.setdefault(r["rowid"], set()).add(c["key"])
    phrase = {}
    words = [t for t in tokens(question) if t not in STOP]
    for a, b in zip(words, words[1:]):
        for r in db.rows(conn, f"SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? AND rowid IN ({marks})", f'"{a} {b}"', *ids):
            phrase[r["rowid"]] = phrase.get(r["rowid"], 0) + 1
    # BM25 over the question's own words: a clause that says "claim" beats one that only matches the synonym "remedy request"
    lit = sorted({t for c in cs if not c.get("carried") for t in {c["key"], *[a for a in c["alts"] if a in tokens(question)]}})
    bm_lit = {}
    if lit:
        for r in db.rows(conn, f"""SELECT rowid, bm25(chunks_fts, 3.0, 1.0, 0.1) AS bm FROM chunks_fts
                                   WHERE chunks_fts MATCH ? AND rowid IN ({marks})""", " OR ".join(f'"{t}"' for t in lit), *ids):
            bm_lit[r["rowid"]] = -r["bm"]
    best_lit = max(bm_lit.values(), default=0) or 1.0
    strong = [c for c in cs if not c["weak"] and not c.get("carried")]
    roots = {_root(a) for c in strong for a in c["alts"]}
    weight = {c["key"]: (0.5 if c["weak"] or c.get("carried") else 1.0) for c in cs}
    total_w = sum(weight.values())
    best_bm = max(-c["bm"] for c in cands) or 1.0
    out = []
    for c in cands:
        got = cover.get(c["id"], set())
        coverage = sum(weight[k] for k in got) / total_w
        strong_cov = (sum(1 for s in strong if s["key"] in got) / len(strong)) if strong else coverage
        text = f'{c["heading"] or ""} {c["body"]}'
        intent_hit = _intent_hit(c["body"], its)
        sents = json.loads(c["sentences_json"])
        label_hit = any(_label_answers(s["text"], roots, its) for s in sents if not s.get("boiler"))
        score = (0.20 * (-c["bm"] / best_bm) + 0.15 * bm_lit.get(c["id"], 0) / best_lit + 0.40 * coverage
                 + 0.08 * min(phrase.get(c["id"], 0), 3) / 3
                 + (0.15 if intent_hit else 0) + (0.12 if label_hit else 0) + (0.10 if named and c["doc_type"] in named else 0)
                 - (0.25 if not c["body"].strip() else 0))
        out.append({"chunk_id": c["id"], "document_id": c["document_id"], "doc_title": c["doc_title"], "filename": c["filename"],
                    "doc_type": c["doc_type"], "page": c["page"], "kind": c["kind"], "section": c["section"], "heading": c["heading"],
                    "body": c["body"], "text": text.strip(), "sentences": sents, "bbox": json.loads(c["bbox_json"]),
                    "ord": c["ord"], "bm25": round(-c["bm"], 3), "coverage": round(coverage, 3), "strong_coverage": round(strong_cov, 3),
                    "matched": sorted(got), "intent_match": intent_hit, "score": round(score, 4)})
    out.sort(key=lambda r: -r["score"])
    return {"concepts": cs, "passages": out[:max(limit, 1) * 3], "missing": missing, "intents": sorted(its), "named_types": named}


def _root(w):
    """Crude stem for matching a field label to a question word: delayed/delay, effective/effect, shipments/shipment."""
    w = w.lower()
    for suf in ("ations", "ation", "ings", "ing", "ives", "ive", "ions", "ion", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            w = w[:-len(suf)]
            break
    return w[:6]


def _intent_hit(text, its):
    return ("duration" in its and bool(DURATION_RE.search(text))) or ("gstin" in its and bool(GSTIN_RE.search(text))) or \
           ("money" in its and bool(MONEY_RE.search(text))) or ("date" in its and bool(DATE_RE.search(text)))


def _label_answers(text, roots, its):
    """'Delay: 2 hours 45 minutes' answers 'how long was it delayed': the label names the asked thing, the value has the asked shape."""
    m = LABEL_SENT.match(text)
    return bool(m and its and {_root(t) for t in tokens(m.group(1))} & roots and _intent_hit(m.group(2), its))


def best_sentence(passage, cs, its):
    """The sentence inside a passage that carries the answer (most concepts + intent signal)."""
    keys = {c["key"]: set(c["alts"]) for c in cs}
    best, best_s = None, -1
    for i, s in enumerate(passage["sentences"]):
        if s.get("boiler"):
            continue
        toks = {_singular(t) for t in tokens(s["text"])} | set(tokens(s["text"]))
        score = sum(1 for k, alts in keys.items() if toks & {_singular(a) for a in alts} | (toks & alts))
        if "duration" in its and DURATION_RE.search(s["text"]):
            score += 2
        if "gstin" in its and GSTIN_RE.search(s["text"]):
            score += 2
        if "money" in its and MONEY_RE.search(s["text"]):
            score += 1
        if "date" in its and DATE_RE.search(s["text"]):
            score += 2
        if _label_answers(s["text"], {_root(a) for alts in keys.values() for a in alts}, its):
            score += 2
        if score > best_s:
            best, best_s = (i, s), score
    return best


def context_for(conn, passage):
    """Parent section + neighbouring chunks of the same document/section, for 'surrounding context'."""
    rows = db.rows(conn, """SELECT ord, heading, body, page FROM chunks WHERE document_id=? AND ord BETWEEN ? AND ?
                            AND COALESCE(section,'') = COALESCE(?, '') ORDER BY ord""",
                   passage["document_id"], passage["ord"] - 1, passage["ord"] + 1, passage["section"])
    return {"section": passage["section"],
            "before": next(({"heading": r["heading"], "text": r["body"][:400], "page": r["page"]} for r in rows if r["ord"] < passage["ord"]), None),
            "after": next(({"heading": r["heading"], "text": r["body"][:400], "page": r["page"]} for r in rows if r["ord"] > passage["ord"]), None)}
