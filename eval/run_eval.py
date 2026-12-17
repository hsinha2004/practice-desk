"""Repeatable evaluation over the bundled demo fixtures.

    python -m eval.run_eval            # writes EVALUATION.md and eval/results.json

Runs in a throwaway data directory: seeds the two demo firms, pushes every fixture through the real upload ->
queue -> extract -> index path, then checks extraction, retrieval, reliability, tenancy and reuse. Each check
records input, expected, observed and a note. Nothing is hard-coded per fixture in the application itself.
"""
import json
import os
import platform
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ["PD_DATA_DIR"] = tempfile.mkdtemp(prefix="pd-eval-")
os.environ["PD_SEED_DEMO"] = "0"
os.environ["PD_DEMO_FAULTS"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, ingest, seed, worker  # noqa: E402
from app.main import app  # noqa: E402
from app.search import answer  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FIX = config.FIXTURES_DIR
H = {"X-Requested-With": "practice-desk"}
RESULTS = []
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def check(cid, area, inp, expected, observed, ok, note=""):
    RESULTS.append({"id": cid, "area": area, "input": inp, "expected": expected, "observed": observed, "pass": bool(ok), "note": note})
    print(f"[{'PASS' if ok else 'FAIL'}] {cid} {area}: {observed}")


def W(name):
    return db.row(db.connect(), "SELECT w.*, f.name AS firm_name FROM workspaces w JOIN firms f ON f.id=w.firm_id WHERE w.name=?", name)


def owner(w):
    return db.row(db.connect(), "SELECT user_id FROM memberships WHERE firm_id=? AND role='owner'", w["firm_id"])["user_id"]


def upload(wsname, rel, fault=None, name=None):
    w = W(wsname)
    return ingest.accept(db.connect(), w, owner(w), name or Path(rel).name, (FIX / rel).read_bytes(), fault)


def doc(wsname, filename):
    return db.row(db.connect(), "SELECT * FROM documents WHERE workspace_id=? AND filename=?", W(wsname)["id"], filename)


def ex_of(d):
    return json.loads(config.extraction_path(d["id"]).read_text())


def ask(wsname, q, doc_id=None):
    return answer.ask(db.connect(), W(wsname), q, doc_id)


def cites(r):
    return [(c["title"], c["page"]) for p in r["parts"] for c in p.get("citations", [])]


def cited_ids(r):
    return {c["document_id"] for p in r["parts"] for c in p.get("citations", [])}


def money(v):
    return f"{v:,.2f}" if isinstance(v, (int, float)) else str(v)


def wait_status(doc_id, statuses, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        s = db.row(db.connect(), "SELECT status FROM documents WHERE id=?", doc_id)["status"]
        if s in statuses:
            return s
        time.sleep(0.05)
    raise TimeoutError(f"{doc_id} never reached {statuses}")


# ---------------------------------------------------------------------------------------------------------- run
def main():
    t_all = time.time()
    db.init()
    seed.ensure_demo(with_files=True)
    extra = [("Pine Studio", "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg"),
             ("Pine Studio", "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf")]
    for wsn, rel in extra:
        upload(wsn, rel)
    t0 = time.time()
    worker.drain(timeout=900)
    batch_seconds = time.time() - t0
    conn = db.connect()
    n_docs = db.row(conn, "SELECT COUNT(*) AS n FROM documents")["n"]
    n_pages = db.row(conn, "SELECT COALESCE(SUM(page_count),0) AS n FROM documents")["n"]

    extraction_checks()
    retrieval_checks()
    cache_checks()
    reliability_checks()
    access_checks()

    meta = {"documents": n_docs, "pages": n_pages, "batch_processing_seconds": round(batch_seconds, 1),
            "total_eval_seconds": round(time.time() - t_all, 1), "python": sys.version.split()[0], "platform": platform.platform(),
            "cpu_count": os.cpu_count(), "worker_threads": 1, "pipeline_version": config.PIPELINE_VERSION, "answer_version": config.ANSWER_VERSION}
    (ROOT / "eval" / "results.json").write_text(json.dumps({"meta": meta, "checks": RESULTS}, indent=1))
    write_markdown(meta)
    failed = [r["id"] for r in RESULTS if not r["pass"]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed" + (f"; failed: {failed}" if failed else ""))
    return 1 if failed else 0


# ---------------------------------------------------------------------------------------------------------- extraction
def extraction_checks():
    d = doc("Juniper Transit", "01_steel_tax_invoice.pdf")
    inv, ex = ex_of(d)["invoice"], ex_of(d)
    seller = next(p for p in ex["parties"] if p["role"] == "seller")
    obs = f"{len(inv['line_items'])} rows; total {money(inv['total']['value'])}; {inv['reconciliation']['status']}; seller {seller['name']} {seller['gstin']['value']}"
    check("X1", "Extraction · text invoice", "Juniper / 01_steel_tax_invoice.pdf (2 pages, text layer)",
          "30 rows; total 112,406.80; reconciled; seller Northforge Steelworks 05DEMOX0441J1ZX", obs,
          len(inv["line_items"]) == 30 and inv["total"]["value"] == 112406.80 and inv["reconciliation"]["status"] == "reconciled"
          and seller["name"] == "Northforge Steelworks" and seller["gstin"]["value"] == "05DEMOX0441J1ZX",
          "Rows span two pages; the page-1 subtotal is checked separately and is not mistaken for the invoice total.")

    d = doc("Juniper Transit", "02_timber_handwritten_scan.pdf")
    ex = ex_of(d)
    inv = ex["invoice"]
    mm = [c for c in inv["reconciliation"]["checks"] if c["status"] == "mismatch"]
    hw = [f for f in ex["review_flags"] if f["type"] == "handwritten"]
    marks = [f for f in ex["review_flags"] if f["page"] == 1 and f["type"] in ("unrecognised_mark", "overlapping_text")]
    obs = (f"routes {[p['route'] for p in ex['pages']]}; {len(inv['line_items'])} rows; printed total {money(inv['total']['value'])}; "
           f"mismatch {[(c['check'], money(c['difference'])) for c in mm]}; handwritten {[(f['page'], f['text']) for f in hw]}; p1 unreadable/overlap flags {len(marks)}")
    check("X2", "Extraction · scanned invoice + handwriting", "Juniper / 02_timber_handwritten_scan.pdf (2-page scan, no text layer)",
          "OCR; 24 rows; printed total 273,877.48 kept; +75.00 mismatch reported; handwritten note flagged",
          obs, ex["pages"][0]["route"] == "ocr" and len(inv["line_items"]) == 24 and inv["total"]["value"] == 273877.48
          and any(abs(c["difference"] - 75.0) < 0.01 for c in mm) and hw and marks,
          "The printed total is never corrected. Page 2's note is transcribed and flagged; page 1's note overlaps print, so it is flagged as unreadable marks and not transcribed (see Limitations).")

    d = doc("Juniper Transit", "01_text_invoice.pdf")
    inv = ex_of(d)["invoice"]
    rows = [(i["description"], i["quantity"], i["unit_price"], i["amount"]) for i in inv["line_items"]]
    obs = f"rows {rows}; subtotal {money(inv['subtotal']['value'])}; charges {[(c['label'], c['value']) for c in inv['charges']]}; total {money(inv['total']['value'])}; {inv['reconciliation']['status']}"
    check("X3", "Extraction · table relationships", "Juniper / 01_text_invoice.pdf (text layer; `pdftotext -layout` scrambles the column order)",
          "3 rows 3,720 / 5,950 / 1,920 under the right headers; subtotal 11,590; handling 300; due 11,890; reconciled", obs,
          [r[3] for r in rows] == [3720.0, 5950.0, 1920.0] and inv["subtotal"]["value"] == 11590.0 and inv["total"]["value"] == 11890.0
          and inv["reconciliation"]["status"] == "reconciled",
          "Cells are assigned to header columns by geometry, not by text order.")

    d = doc("Pine Studio", "03_scanned_invoice.png")
    ex = ex_of(d)
    inv = ex["invoice"]
    rows_sum = sum(i["amount"] or 0 for i in inv["line_items"])
    obs = f"route {ex['pages'][0]['route']}; rows sum {money(rows_sum)}; printed total {money(inv['total']['value'])}; status {inv['reconciliation']['status']}; flags {[(f['type'], f['text']) for f in ex['review_flags']]}"
    check("X4", "Extraction · PNG scan mismatch", "Pine Studio (other firm) / 03_scanned_invoice.png",
          "rows 3,240 vs printed 3,250 → mismatch +10.00 reported, not corrected; scribble flagged", obs,
          abs(rows_sum - 3240) < 0.01 and inv["total"]["value"] == 3250.0 and inv["reconciliation"]["status"] == "mismatch" and ex["review_flags"])

    d = doc("Pine Studio", "timber_invoice_handwritten_rotated.jpg")
    ex = ex_of(d)
    inv = ex["invoice"]
    obs = f"rotation applied {ex['pages'][0]['rotation_applied']}°; invoice no {inv['invoice_number']['value']}; vendor {inv['vendor']['value']}; {len(inv['line_items'])} rows"
    check("X5", "Extraction · rotated photo", "Pine Studio / timber_invoice_handwritten_rotated.jpg (page turned 90°)",
          "rotation detected and corrected; CT-205 by Cedarline Timber Company; 16 page-1 rows", obs,
          ex["pages"][0]["rotation_applied"] in (90, 270) and inv["invoice_number"]["value"] == "CT-205"
          and inv["vendor"]["value"] == "Cedarline Timber Company" and len(inv["line_items"]) == 16,
          "Citations point into the upright page image the viewer shows.")

    d = doc("Meridian Venue Works", "04_GST_sectionwise_invoice_register.pdf")
    ex = ex_of(d)
    recs = [r for p in ex["pages"] for b in p["blocks"] if b["type"] == "table" for r in b["rows"] if r["cells"][0]["text"].strip().isdigit()]
    sections = {}
    for r in recs:
        sections[r["cells"][1]["text"]] = sections.get(r["cells"][1]["text"], 0) + 1
    header = [h["text"] for h in next(b for b in ex["pages"][0]["blocks"] if b["type"] == "table")["header"]]
    obs = f"{len(recs)} records over {ex['page_count']} pages; sections {sections}; header {header[:6]}…"
    check("X6", "Extraction · multi-page register", "Meridian / 04_GST_sectionwise_invoice_register.pdf (7 landscape pages)",
          "173 numbered records; B2B 119, CREDIT 21, AMEND 20, B2C 13; columns in printed order", obs,
          len(recs) == 173 and sections == {"B2B": 119, "CREDIT": 21, "AMEND": 20, "B2C": 13} and header[:4] == ["#", "Section", "Period", "Counterparty"],
          "Each page's footer ('Records 1 to 25 of 173 …') is kept as a separate non-record row.")

    d = doc("Meridian Venue Works", "03_manufacturer_registration_scan.pdf")
    ex = ex_of(d)
    reg = next(p for p in ex["parties"] if p["role"] == "gst_registrant")
    hw = [f["text"] for f in ex["review_flags"] if f["type"] == "handwritten"]
    obs = f"type {ex['doc_type']}; registrant {reg['name']} aliases {reg['aliases']} GSTIN {reg['gstin']['value']}; handwritten {hw}"
    check("X7", "Extraction · registration scan", "Meridian / 03_manufacturer_registration_scan.pdf",
          "GST registration of Arcbeam Rolling Works (trade name Arcbeam Industrial Steel), 05DEMOX0105A1ZX; handwritten note flagged", obs,
          ex["doc_type"] == "gst_registration" and reg["name"] == "Arcbeam Rolling Works" and "Arcbeam Industrial Steel" in reg["aliases"]
          and reg["gstin"]["value"] == "05DEMOX0105A1ZX" and hw)

    d = doc("Cedar Fulfilment", "03_mixed_packet_handwritten_receiving_log.pdf")
    ex = ex_of(d)
    low = [f for f in ex["review_flags"] if f["type"] in ("low_confidence", "illegible")]
    hw = [f for f in ex["review_flags"] if f["type"] == "handwritten"]
    obs = f"routes {[p['route'] for p in ex['pages']]}; {len(hw)} handwritten regions; {len(low)} low-confidence/illegible regions flagged"
    check("X8", "Extraction · mixed packet", "Cedar / 03_mixed_packet_handwritten_receiving_log.pdf (p1 typed, p2 handwritten log)",
          "p1 read from the text layer, p2 by OCR; handwriting transcribed with confidence; doubtful cells flagged, not guessed", obs,
          ex["pages"][0]["route"] == "text_layer" and ex["pages"][1]["route"] in ("ocr", "mixed") and hw and low,
          "Text under 0.60 confidence is withheld as [illegible]; 0.60–0.85 is shown but flagged for review.")

    d = doc("Pine Studio", "corrupted_invoice_expected_failure.pdf")
    job = db.row(db.connect(), "SELECT attempts FROM jobs WHERE document_id=?", d["id"])
    others = db.rows(db.connect(), "SELECT status FROM documents WHERE workspace_id=? AND id<>?", d["workspace_id"], d["id"])
    obs = f"{d['status']} in {d['failed_stage']} [{d['error_code']}] after {job['attempts']} attempt; other docs in workspace: {[o['status'] for o in others]}"
    check("X9", "Extraction · unreadable file", "Pine Studio / corrupted_invoice_expected_failure.pdf (59 bytes)",
          "Failed in extraction (unreadable_pdf), no retries, other documents unaffected", obs,
          d["status"] == "failed" and d["failed_stage"] == "extraction" and d["error_code"] == "unreadable_pdf" and job["attempts"] == 1
          and all(o["status"] == "ready" for o in others))


# ---------------------------------------------------------------------------------------------------------- retrieval
def retrieval_checks():
    q = "Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?"
    r = ask("Juniper Transit", q)
    s = r["summary"]
    check("Q1", "Retrieval · supplier roles", f"Juniper: \"{q}\"",
          "Northforge (steel), Cedarline (timber), Dockstep (shoes; Lockstep is only the manufacturer); 05DEMOX0205T1ZX; cited", s[:400],
          all(x in s for x in ("Northforge Steelworks", "Cedarline Timber Company", "Dockstep Industrial Footwear", "05DEMOX0205T1ZX")) and cites(r),
          f"{len(cites(r))} citations, e.g. {cites(r)[:2]}")

    q = ("Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer? "
         "Cite the supplier's bill and the manufacturer's registration separately.")
    r = ask("Meridian Venue Works", q)
    s = r["summary"]
    gst = next(p for p in r["parts"] if p["intent"].startswith("gstin"))
    check("Q2", "Retrieval · seller vs manufacturer vs registrant", f"Meridian: \"{q[:90]}…\"",
          "Seller Rivetlane (bill); manufacturer Arcbeam; GSTIN 05DEMOX0105A1ZX cited to the registration; seller GSTIN not reused", s[:400],
          "Rivetlane Metals Distribution" in s and "Arcbeam Rolling Works" in s and "05DEMOX0105A1ZX" in gst["answer"]
          and "05DEMOX0071R1ZX" not in gst["answer"] and any("Registration" in c["title"] for c in gst["citations"]),
          f"GSTIN citation: {[(c['title'], c['page']) for c in gst['citations']]}")

    a, b = ask("Juniper Transit", "Who supplied our steel?"), ask("Meridian Venue Works", "Who supplied our steel?")
    check("Q3", "Tenancy · same question, two clients", "\"Who supplied our steel?\" in Juniper, then in Meridian (same firm)",
          "Juniper → Northforge Steelworks only; Meridian → Rivetlane Metals Distribution only", f"Juniper: {a['summary'][:90]} | Meridian: {b['summary'][:90]}",
          "Northforge" in a["summary"] and "Rivetlane" not in a["summary"] and "Rivetlane" in b["summary"] and "Northforge" not in b["summary"],
          "Different cache keys, document sets and citations; no chat context carries over.")

    q = "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?"
    r = ask("Cedar Fulfilment", q)
    p1, p2 = r["parts"][0], r["parts"][1] if len(r["parts"]) > 1 else {"answer": ""}
    check("Q4", "Retrieval · buried clause", f"Cedar: \"{q[:80]}…\"",
          "14 calendar days after the scheduled delivery date (§13.2, p.13), overriding the 30-day standard rule (§1.2, p.1)",
          f"{p1['answer'][:200]} | conflicts: {[(c['relation'], c['value'], c['page']) for c in p1.get('conflicts', [])]}",
          "14 calendar days" in p1["answer"] and any(c["page"] == 13 for c in p1["citations"])
          and any(c["relation"] == "overridden" and c["page"] == 1 for c in p1.get("conflicts", [])),
          f"Ranked evidence sent to the answer step: {len(r['evidence'])} passages (not the 24-page agreement).")
    check("Q5", "Retrieval · conflicting sources", "Same question, part 2",
          "The notice does not state the deadline; the agreement supplies it", p2["answer"][:300],
          "does not" in p2["answer"] and "14 calendar days" in p2["answer"])

    q = "What is the late payment interest rate?"
    r = ask("Cedar Fulfilment", q)
    check("Q6", "Retrieval · unanswerable", f"Cedar: \"{q}\"", f"\"{answer.NOT_FOUND}\" with no citations", r["parts"][0]["answer"][:160],
          r["status"] == "not_found" and r["parts"][0]["answer"].startswith(answer.NOT_FOUND) and not cites(r),
          "Abstains instead of citing the nearest invoice or payment clause.")

    q = "What GSTIN belongs to the manufacturer of the safety shoes?"
    r = ask("Juniper Transit", q)
    check("Q7", "Retrieval · no inferred GSTIN", f"Juniper: \"{q}\"",
          "Manufacturer Lockstep Footwear Works; its GSTIN is not found (the seller Dockstep's GSTIN must not be used)", r["summary"][:260],
          "Lockstep Footwear Works" in r["summary"] and answer.NOT_FOUND in r["summary"] and "05DEMOX0119D1ZX" not in r["summary"])

    q = "Which invoice does the credit note reference?"
    r = ask("Meridian Venue Works", q)
    check("Q8", "Retrieval · amendment link", f"Meridian: \"{q}\"", "CN-RM-071 references original invoice RM-071", r["summary"][:200],
          "RM-071" in r["summary"] and any("CN-RM-071" in t for t, _ in cites(r)))


# ---------------------------------------------------------------------------------------------------------- cache
def cache_checks():
    q = "What is the claim deadline for a delayed temperature-controlled shipment?"
    a = ask("Cedar Fulfilment", q)
    b = ask("Cedar Fulfilment", "  what is the CLAIM deadline for a delayed temperature-controlled shipment ")
    check("C1", "Reuse · repeat query", f"Cedar: \"{q}\" asked twice (second with different case/spacing)",
          "Second call is a cache hit with the same key and identical answer; marked as reused", f"first hit={a['cache']['hit']} {a['latency_ms']} ms; second hit={b['cache']['hit']} "
          f"{b['latency_ms']} ms; key {b['cache']['key']}; age {b['cache']['age_seconds']}s", b["cache"]["hit"] and b["cache"]["key"] == a["cache"]["key"]
          and b["parts"] == a["parts"], "Key = sha256(firm, workspace, normalised question, document scope, index version, pipeline version, answer version).")
    other = ask("Juniper Transit", q)
    check("C2", "Reuse · scoped to workspace", "Same question in Juniper", "Not reused across workspaces", f"hit={other['cache']['hit']} key {other['cache']['key']}",
          not other["cache"]["hit"] and other["cache"]["key"] != a["cache"]["key"])


# ---------------------------------------------------------------------------------------------------------- reliability
def reliability_checks():
    conn = db.connect()
    jw = W("Juniper Transit")
    before = db.row(conn, "SELECT COUNT(*) AS n FROM documents WHERE workspace_id=?", jw["id"])["n"]
    first = ask("Juniper Transit", "Who supplied our steel?")
    r = upload("Juniper Transit", "01_Juniper_Transit/01_steel_tax_invoice.pdf", name="steel_copy_renamed.pdf")
    after = db.row(conn, "SELECT COUNT(*) AS n FROM documents WHERE workspace_id=?", jw["id"])["n"]
    again = answer.compute(conn, W("Juniper Transit"), "Who supplied our steel?")
    check("B1", "Reliability · duplicate upload", "Re-upload the steel invoice bytes under a new filename",
          "Reported as duplicate of the existing document; no new record; no duplicate search hit",
          f"status {r['status']} → {r['document_id']}; documents {before}→{after}; steel citations {len(cites(first))}→{len(cites(again))}",
          r["status"] == "duplicate" and before == after and len(cites(first)) == len(cites(again)))

    # Upload during a query: a background worker processes the new document while questions are answered.
    q = "How many pallets of thermal sleeves were accepted?"
    w = worker.Worker(threads=1)
    ts = w.start()
    try:
        v0 = W("Juniper Transit")["index_version"]
        pre = ask("Juniper Transit", q)
        up = upload("Juniper Transit", "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf", name="receiving_log_copy.pdf")
        wait_status(up["document_id"], ("processing",))
        during = ask("Juniper Transit", q)
        wait_status(up["document_id"], ("ready", "failed"))
        post = ask("Juniper Transit", q)
    finally:
        w.stop.set()
        for t in ts:
            t.join(timeout=30)
    check("B2", "Reliability · upload during query", f"Juniper: \"{q}\" before, during and after uploading a receiving log",
          "Before/during: answered from Ready docs only, scope note says 1 document still processing; after: new doc searchable, index version +1, cache not reused",
          f"before: {pre['status']}; during: {during['status']} — \"{during['scope']['note']}\"; after: {post['status']} — {post['summary'][:120]} "
          f"(index v{v0}→v{post['cache']['index_version']}, cache hit={post['cache']['hit']})",
          pre["status"] == "not_found" and during["status"] == "not_found" and during["scope"]["processing"] == 1
          and post["status"] == "answered" and "47" in post["summary"] and post["cache"]["index_version"] == v0 + 1 and not post["cache"]["hit"])

    r = upload("Cedar Fulfilment", "04_OCR_And_Recovery/01_text_invoice.pdf", fault="extract_transient_once")
    worker.drain(timeout=120)
    d = db.row(conn, "SELECT status FROM documents WHERE id=?", r["document_id"])
    ev = [e["event"] for e in db.rows(conn, "SELECT event FROM job_events WHERE document_id=? ORDER BY id", r["document_id"])]
    check("B3", "Reliability · transient failure recovery", "Upload with simulated transient OCR outage on attempt 1",
          "Retry scheduled with backoff, then Ready on attempt 2", f"{d['status']}; events {ev}",
          d["status"] == "ready" and ev.count("retry_scheduled") == 1 and ev.count("started") == 2)

    clean = upload("Meridian Venue Works", "04_OCR_And_Recovery/01_text_invoice.pdf")
    flaky = upload("Pine Studio", "04_OCR_And_Recovery/01_text_invoice.pdf", fault="index_transient_once")
    worker.drain(timeout=120)
    n = {k: db.row(conn, "SELECT COUNT(*) AS n FROM chunks WHERE document_id=?", v["document_id"])["n"] for k, v in (("clean", clean), ("flaky", flaky))}
    orphans = db.row(conn, "SELECT (SELECT COUNT(*) FROM chunks_fts) - (SELECT COUNT(*) FROM chunks) AS n")["n"]
    check("B4", "Reliability · idempotent retry", "Indexing fails after a partial write on attempt 1, then retries",
          "Same chunk count as a clean run; no orphaned index rows", f"chunks clean={n['clean']} retried={n['flaky']}; orphan FTS rows {orphans}",
          n["clean"] == n["flaky"] > 0 and orphans == 0)

    r = upload("Cedar Fulfilment", "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf", fault="index_transient_always")
    worker.drain(timeout=120)
    d = db.row(conn, "SELECT * FROM documents WHERE id=?", r["document_id"])
    job = db.row(conn, "SELECT attempts, state FROM jobs WHERE document_id=?", r["document_id"])
    still = ask("Cedar Fulfilment", "What is the claim deadline for a delayed temperature-controlled shipment?")
    check("B5", "Reliability · bounded retries", "Indexing fails on every attempt", f"Failed in indexing after {config.MAX_ATTEMPTS} attempts; earlier docs still answer",
          f"{d['status']} in {d['failed_stage']} after {job['attempts']} attempts; deadline query still {still['status']}",
          d["status"] == "failed" and d["failed_stage"] == "indexing" and job["attempts"] == config.MAX_ATTEMPTS and still["status"] == "answered",
          "Backoff 2 s, 4 s; then Failed with the stage shown. A manual Retry resumes at indexing using the saved extraction.")

    r = upload("Meridian Venue Works", "04_OCR_And_Recovery/timber_invoice_handwritten_page.png")
    j = worker.claim(conn, "worker-that-crashes")
    conn.execute("UPDATE jobs SET lease_expires_at=? WHERE id=?", (db.now() - 1, j["id"]))
    worker.drain(timeout=180)
    d = db.row(conn, "SELECT status FROM documents WHERE id=?", r["document_id"])
    ev = [e["event"] for e in db.rows(conn, "SELECT event FROM job_events WHERE document_id=? ORDER BY id", r["document_id"])]
    check("B6", "Reliability · worker crash", "Worker claims a job and dies (lease expires)", "Job re-queued by lease recovery and completed by another worker",
          f"{d['status']}; events {ev}", d["status"] == "ready" and "lease_expired" in ev)

    # One firm queries while another firm's upload is processing.
    w = worker.Worker(threads=1)
    ts = w.start()
    try:
        r = upload("Cedar Fulfilment", "01_Juniper_Transit/02_timber_handwritten_scan.pdf")
        wait_status(r["document_id"], ("processing",))
        lat, got = [], set()
        pine = {d["id"] for d in db.rows(conn, "SELECT id FROM documents WHERE workspace_id=?", W("Pine Studio")["id"])}
        for qq in ("What is the total amount due?", "Who is the seller?", "What is the invoice number?"):
            res = ask("Pine Studio", qq)
            lat.append(res["latency_ms"])
            got |= cited_ids(res)
        status_mid = db.row(conn, "SELECT status FROM documents WHERE id=?", r["document_id"])["status"]
        wait_status(r["document_id"], ("ready", "failed"), timeout=300)
    finally:
        w.stop.set()
        for t in ts:
            t.join(timeout=60)
    check("B7", "Tenancy · cross-firm isolation under load", "Harbourview asks 3 questions while Ledgerline's 2-page OCR scan is processing",
          "Harbourview answers stay fast and contain only Pine Studio documents", f"Ledgerline doc {status_mid} during the queries; Harbourview latencies {lat} ms; cited {len(got)} document(s), all in Pine Studio: {bool(got) and got <= pine}",
          status_mid == "processing" and max(lat) < 2000 and bool(got) and got <= pine,
          "Queries never wait for OCR: workers run in a separate process, and the per-firm concurrency cap stops one firm's batch from taking every worker.")


# ---------------------------------------------------------------------------------------------------------- access
def access_checks():
    jw = W("Juniper Transit")
    d = doc("Juniper Transit", "01_steel_tax_invoice.pdf")
    link = f"/api/workspaces/{jw['id']}/documents/{d['id']}/pages/1.png"
    detail = f"/api/workspaces/{jw['id']}/documents/{d['id']}"
    out = {}
    for email in ("arjun@ledgerline.test", "meera@ledgerline.test", "sam@harbourview.test", "ops@junipertransit.test"):
        with TestClient(app) as c:
            assert c.post("/api/auth/login", json={"email": email, "password": config.DEMO_PASSWORD}, headers=H).status_code == 200
            out[email] = (c.get(link).status_code, c.get(detail).status_code,
                          c.post(f"/api/workspaces/{jw['id']}/ask", json={"question": "Who supplied our steel?"}, headers=H).status_code,
                          c.get(f"/api/workspaces/{W('Meridian Venue Works')['id']}/documents").status_code)
    check("A1", "Access · unassigned member of same firm", f"meera@ledgerline.test opens a Juniper citation link {link.split('/documents/')[0]}/…",
          "404 on citation image, document and ask", f"(page, doc, ask, Meridian list) = {out['meera@ledgerline.test']}",
          out["meera@ledgerline.test"][:3] == (404, 404, 404) and out["meera@ledgerline.test"][3] == 200, "Meera is assigned to Meridian only.")
    check("A2", "Access · member of another firm", "sam@harbourview.test opens the same link", "404 everywhere in Ledgerline",
          f"(page, doc, ask, Meridian list) = {out['sam@harbourview.test']}", out["sam@harbourview.test"] == (404, 404, 404, 404))
    check("A3", "Access · assigned users", "arjun (assigned accountant) and ops@junipertransit (client user)",
          "200 inside Juniper; the client user gets 404 in Meridian", f"arjun {out['arjun@ledgerline.test']}; client {out['ops@junipertransit.test']}",
          out["arjun@ledgerline.test"][:3] == (200, 200, 200) and out["ops@junipertransit.test"] == (200, 200, 200, 404))
    with TestClient(app) as c:
        c.post("/api/auth/signup", json={"email": "newfirm@example.test", "password": "eval-password-1", "firm_name": "Ledgerline Associates"}, headers=H)
        me = c.get("/api/me").json()
        code = c.get(f"/api/workspaces/{jw['id']}/documents").status_code
    check("A4", "Access · self-serve signup", "Sign up with the firm name 'Ledgerline Associates'", "A new, empty firm owned by the new user; no access to the existing firm",
          f"firms {[(f['name'], f['role'], len(f['workspaces'])) for f in me['firms']]}; Juniper → {code}", len(me["firms"]) == 1 and not me["firms"][0]["workspaces"] and code == 404)


# ---------------------------------------------------------------------------------------------------------- report
def write_markdown(meta):
    passed = sum(r["pass"] for r in RESULTS)
    esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    lines = [
        "# Evaluation", "",
        f"**{passed} / {len(RESULTS)} checks passed** · generated by `python -m eval.run_eval` · raw results in `eval/results.json`.", "",
        f"Corpus: {meta['documents']} documents / {meta['pages']} pages (all bundled fixtures, plus fault-injected and duplicate uploads). "
        f"Seed batch processed in {meta['batch_processing_seconds']} s on one worker thread ({meta['platform']}, {meta['cpu_count']} logical CPUs, "
        f"Python {meta['python']}); whole evaluation {meta['total_eval_seconds']} s. Pipeline `{meta['pipeline_version']}`, answers `{meta['answer_version']}`.", "",
        "Every check runs the real path: HTTP or module call → upload acceptance → job queue → extraction → index → answer. "
        "Nothing in the application is specific to these fixtures.", "",
        "| ID | Area | Input | Expected | Observed | Result |", "|---|---|---|---|---|---|"]
    for r in RESULTS:
        lines.append(f"| {r['id']} | {esc(r['area'])} | {esc(r['input'])} | {esc(r['expected'])} | {esc(r['observed'])[:420]} | {'✅ pass' if r['pass'] else '❌ fail'} |")
    lines += ["", "## Notes per check", ""]
    for r in RESULTS:
        if r["note"]:
            lines.append(f"- **{r['id']}**: {r['note']}")
    lines += ["", "## Limitations observed", "",
              "1. **Handwriting written over print is not transcribed.** On CT-205 page 1, the note \"Recheck freight - hold for review\" "
              "crosses printed text. OCR detects ink there but returns no reliable text, so the region is flagged as *unrecognised mark* or "
              "*overlapping text* for human review instead of being guessed. The same note on page 2 is clear and is transcribed. Fixing this "
              "needs a handwriting-specific model (for example TrOCR or a hosted document AI) on flagged regions only.",
              "2. **OCR character slips on dense IDs.** In the skewed timber scan, SKUs such as `CT-005` are read as `CT---05` with confidence 0.77–0.83, "
              "and `CT-003` as `CT-03` with 0.86, above the review threshold. Every SKU whose shape differs from the rest of its column is flagged "
              "as a possible misread, whatever the confidence; the text is not corrected, and SKUs are not used as keys anywhere.",
              "3. **Answers are extractive.** The answer shows the supporting sentence, its section, and the facts that were found. It does not paraphrase. "
              "Questions outside the supported intents (supplier, manufacturer, GSTIN by role or entity, passage questions) fall back to ranked "
              "passages, which can be wordier than a generated answer.",
              "4. **Dates are read as DD/MM** when ambiguous (Indian convention). The assumption is recorded on the field (`assumption`).", ""]
    (ROOT / "EVALUATION.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
