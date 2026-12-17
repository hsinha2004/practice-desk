"""Check a running Practice Desk against the brief's five demonstrations, over HTTP, the way a reviewer clicks through.

    PD_DEMO_PASSWORD=... python -m eval.demo_check https://practice-desk-he0j.onrender.com
    python -m eval.demo_check http://localhost:8000      # asks for the demo password if PD_DEMO_PASSWORD is unset

Signs in as the seeded demo users, imports bundled samples through the normal upload path and uploads small
generated PDFs marked with a per-run word, so it can run again against the same deployment. Each run adds a few
documents to Juniper Transit and one throwaway firm (the live demo resets when it next wakes from sleep).
Exit code 0 when every check passes. `python -m eval.run_eval` is the full, in-process evaluation (EVALUATION.md).
"""
import getpass
import os
import random
import secrets
import string
import sys
import time

import httpx
import pymupdf

H = {"X-Requested-With": "practice-desk"}
RESULTS = []
DEADLINE_Q = ("What is the claim deadline for a delayed temperature-controlled shipment? "
              "Does the service notice state a different deadline, or does the agreement supply it?")
MERIDIAN_Q = ("Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer? "
              "Cite the supplier's bill and the manufacturer's registration separately.")


def ok(cond, msg):
    RESULTS.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + msg, flush=True)


def session(base, email, pw):
    c = httpx.Client(base_url=base, timeout=180, headers=H)
    r = c.post("/api/auth/login", json={"email": email, "password": pw})
    if r.status_code != 200:
        sys.exit(f"Sign-in failed for {email}: HTTP {r.status_code} {r.text[:200]}")
    c.headers["Cookie"] = f"pd_session={r.cookies['pd_session']}"  # the cookie is Secure on https; send it by hand on plain http too
    return c


def docs(c, w):
    return {d["filename"]: d for d in c.get(f"/api/workspaces/{w}/documents").json()["documents"]}


def wait(c, w, doc_id, until=("ready", "failed"), limit=300):
    end = time.time() + limit
    while True:
        d = c.get(f"/api/workspaces/{w}/documents/{doc_id}").json()
        if d["status"] in until or time.time() > end:
            return d
        time.sleep(1.5)


def ask(c, w, q):
    return c.post(f"/api/workspaces/{w}/ask", json={"question": q}).json()


def text(a):
    return " ".join(p["answer"] for p in a["parts"])


def cites(a):
    return [x for p in a["parts"] for x in p["citations"]]


def sample(c, w, path):
    return c.post(f"/api/workspaces/{w}/samples", json={"path": path}).json()["results"][0]


def upload_pdf(c, w, name, lines, simulate=None):
    d = pymupdf.open()
    pg = d.new_page()
    for i, line in enumerate(lines):
        pg.insert_text((50, 80 + 24 * i), line)
    r = c.post(f"/api/workspaces/{w}/documents", files={"files": (name, d.tobytes(), "application/pdf")},
               data={"simulate": simulate} if simulate else None)
    return r.json()["results"][0]


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    base = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
    pw = os.environ.get("PD_DEMO_PASSWORD") or getpass.getpass("Demo password: ")
    word = "zq" + "".join(random.choices(string.ascii_lowercase, k=8))  # appears in no other document, so this run's upload is the only match
    u = {e.split("@")[0]: session(base, e, pw) for e in
         ("priya@ledgerline.test", "arjun@ledgerline.test", "meera@ledgerline.test", "ops@junipertransit.test", "sam@harbourview.test")}
    ws = {w["name"]: w["id"] for f in u["priya"].get("/api/me").json()["firms"] for w in f["workspaces"]}
    J, M, C = ws["Juniper Transit"], ws["Meridian Venue Works"], ws["Cedar Fulfilment"]
    P = u["sam"].get("/api/me").json()["firms"][0]["workspaces"][0]["id"]
    p = u["priya"]

    t0 = time.time()
    while time.time() - t0 < 600 and any(d["status"] in ("queued", "processing") for w in (J, M, C) for d in docs(p, w).values()):
        time.sleep(3)
    print(f"Signed in as 5 demo users at {base}; seeded documents settled after {time.time() - t0:.0f} s")

    print("\nDemonstration 1: a selectable-text invoice and a scanned invoice")
    jd = docs(p, J)
    steel, scan = jd["01_steel_tax_invoice.pdf"], jd["02_timber_handwritten_scan.pdf"]
    inv = p.get(f"/api/workspaces/{J}/documents/{steel['id']}/extraction").json()["invoice"]
    ok(len(inv["line_items"]) == 30 and inv["total"]["value"] == 112406.80 and inv["reconciliation"]["status"] == "reconciled",
       "text invoice NST-441: 30 structured rows, printed total 112,406.80, rows reconcile with the total")
    ok(all(it["page"] and len(it["bbox"]) == 4 and all(len(x["bbox"]) == 4 for x in it["cells"].values()) for it in inv["line_items"]),
       "every row and every cell points to a page and a bounding box")
    ex = p.get(f"/api/workspaces/{J}/documents/{scan['id']}/extraction").json()
    mism = [x for x in ex["invoice"]["reconciliation"]["checks"] if x["status"] == "mismatch"]
    ok([pg["route"] for pg in ex["pages"]] == ["ocr", "ocr"] and len(ex["invoice"]["line_items"]) == 24,
       "scanned invoice CT-205: both pages read by OCR, 24 structured rows")
    ok(ex["invoice"]["total"]["value"] == 273877.48 and any(abs(x["difference"] - 75) < 0.01 for x in mism),
       "scanned invoice: printed total 273,877.48 kept as printed, the +75.00 mismatch with the rows reported")
    hw = [(f["page"], f["text"]) for f in ex["review_flags"] if f["type"] == "handwritten"]
    ok(hw, f"handwritten note represented as a review flag with page and box: {hw}")
    r = p.get(f"/api/workspaces/{J}/documents/{scan['id']}/pages/1.png")
    ok(r.status_code == 200 and r.content[:4] == b"\x89PNG", "page image for highlighting a citation is served")

    print("\nDemonstration 2: a buried clause in the 24-page agreement, and a question left unanswered")
    a = ask(u["arjun"], C, DEADLINE_Q)
    first = a["parts"][0]
    ok("14 calendar days" in first["answer"] and any(x["page"] == 13 for x in first["citations"]),
       "claim deadline: 14 calendar days, cited to the clause on page 13")
    ok(any(x["relation"] == "overridden" and x["page"] == 1 for x in first["conflicts"]),
       "the general 30-day rule on page 1 is shown as overridden, not hidden")
    ok(len(a["parts"]) > 1 and "does not state" in a["parts"][1]["answer"], "the service notice is shown not to state a deadline")
    ok(0 < len(a["evidence"]) <= 10, f"answer built from {len(a['evidence'])} ranked passages, not the whole agreement")
    a = ask(u["arjun"], C, "What is the late payment interest rate?")
    ok(a["status"] == "not_found" and text(a).startswith("Not found in the indexed documents") and not cites(a),
       "late payment interest: 'Not found in the indexed documents', no citations")

    print("\nDemonstration 3: upload while querying, a duplicate upload, a bad file, a recovered failure")
    q = f"What is the {word}?"
    before = ask(p, J, q)
    r = upload_pdf(p, J, f"review-{word}.pdf", ["INVOICE", "Seller: Kestrel Survey Instruments",
                                                f"{word.capitalize()}: INR 640.00"])
    during, steel_q = ask(p, J, q), ask(p, J, "Who supplied our steel?")
    ok(r["status"] == "accepted" and r["document_id"], f"upload acknowledged at once with document id {r['document_id']}")
    ok("Northforge" in text(steel_q), "documents already indexed keep answering while the upload is processing")
    if during["scope"]["processing"]:
        ok(during["status"] == "not_found" and "still processing" in during["scope"]["note"],
           f"query during processing searches Ready documents only and says so: {during['scope']['note']!r}")
    else:
        print("INFO the upload was Ready before the query ran, so there was no processing window to show")
    d = wait(p, J, r["document_id"])
    after = ask(p, J, q)
    ok(before["status"] == "not_found" and d["status"] == "ready" and after["status"] != "not_found"
       and r["document_id"] in {x["document_id"] for x in cites(after)},
       f"new document searchable once Ready: {text(after)[:90]!r}")
    n = len(docs(p, J))
    dup = sample(p, J, "01_Juniper_Transit/01_steel_tax_invoice.pdf")
    ok(dup["status"] == "duplicate" and dup["document_id"] == steel["id"] and len(docs(p, J)) == n,
       "same bytes uploaded again: reported as a duplicate of the existing document, no new record")
    northforge = {x["document_id"] for x in cites(ask(p, J, "Who supplied our steel?")) if "Northforge" in (x.get("title") or "")}
    ok(northforge == {steel["id"]}, "the steel answer still cites one document: no duplicate search hit")
    bad = sample(p, J, "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf")
    d = wait(p, J, bad["document_id"])
    ok(d["status"] == "failed" and d["failed_stage"] == "extraction", f"damaged PDF: Failed in extraction [{d['error_code']}]")
    ok("Northforge" in text(ask(p, J, "Who supplied our steel?")), "the failure does not disrupt other documents")
    r = upload_pdf(p, J, f"review-{word}-flaky.pdf", ["INVOICE", f"Transient failure check {word}"], "extract_transient_once")
    d = wait(p, J, r["document_id"])
    events = [e["event"] for e in d["events"]]
    ok(d["status"] == "ready" and "retry_scheduled" in events, f"simulated transient extraction failure retried, then Ready: {events}")

    print("\nDemonstration 4: repeat-query reuse and how stale results are avoided (full evaluation: EVALUATION.md)")
    a1 = ask(u["arjun"], C, DEADLINE_Q)
    a2 = ask(u["arjun"], C, "  " + DEADLINE_Q.upper() + "  ")
    ok(a2["cache"]["hit"] and a2["cache"]["key"] == a1["cache"]["key"] and text(a2) == text(a1),
       f"same question again (different case and spacing): reused answer, key {a2['cache']['key']}, hit {a2['cache']['hits']}")
    ok(ask(p, J, DEADLINE_Q)["cache"]["key"] != a1["cache"]["key"], "the same question in another workspace uses a different key")
    ok(after["cache"]["index_version"] > during["cache"]["index_version"] and not after["cache"]["hit"],
       f"a new Ready document moved Juniper's index v{during['cache']['index_version']} to v{after['cache']['index_version']}; "
       "the answer was computed fresh, not reused")

    print("\nDemonstration 5: two firms, client boundaries, one firm querying while another's upload processes")
    a, b = ask(u["arjun"], J, "Who supplied our steel?"), ask(u["meera"], M, "Who supplied our steel?")
    ok("Northforge" in text(a) and "Rivetlane" not in text(a), f"Juniper (arjun): {text(a)[:80]!r}")
    ok("Rivetlane" in text(b) and "Northforge" not in text(b), f"Meridian (meera): {text(b)[:80]!r}")
    m = ask(u["meera"], M, MERIDIAN_Q)
    ok("Arcbeam" in text(m) and "05DEMOX0105A1ZX" in text(m) and any("Registration" in (x.get("title") or "") for x in cites(m)),
       "Meridian: manufacturer Arcbeam named apart from the seller; its GSTIN cited to the registration")
    link = f"/api/workspaces/{J}/documents/{steel['id']}"
    for who, label in (("meera", "an unassigned member of the same firm"), ("sam", "a member of another firm")):
        codes = {u[who].get(link + s).status_code for s in ("", "/extraction", "/file", "/pages/1.png")}
        codes |= {u[who].get(f"/api/workspaces/{J}/export.json").status_code,
                  u[who].post(f"/api/workspaces/{J}/ask", json={"question": "steel"}).status_code}
        ok(codes == {404}, f"Juniper citation link denied to {who}, {label}: 404 on document, extraction, file, page image, export, ask")
    ok(u["ops"].get(link).status_code == 200 and u["ops"].get(f"/api/workspaces/{C}/documents").status_code == 404,
       "client user ops@junipertransit opens Juniper only")
    pine = {d["id"] for d in docs(u["sam"], P).values()}
    r = upload_pdf(p, J, f"review-{word}-busy.pdf", ["INVOICE", f"Cross-firm load check {word}"])
    times, answers = [], []
    for _ in range(3):
        t = time.perf_counter()
        answers.append(ask(u["sam"], P, "Who supplied the receipt rolls?"))
        times.append(round((time.perf_counter() - t) * 1000))
    state = p.get(f"/api/workspaces/{J}/documents/{r['document_id']}").json()["status"]
    ok(all("Quartz Paper" in text(x) and {c["document_id"] for c in cites(x)} <= pine for x in answers),
       f"Harbourview answered from its own documents in {times} ms (round trip) while Ledgerline's upload was {state}")
    fresh = httpx.Client(base_url=base, timeout=60, headers=H)
    r = fresh.post("/api/auth/signup", json={"email": f"review-{word}@example.test", "password": secrets.token_urlsafe(16),
                                             "name": "Review check", "firm_name": "Ledgerline Associates"})
    fresh.headers["Cookie"] = f"pd_session={r.cookies.get('pd_session')}"
    firms = fresh.get("/api/me").json()["firms"] if r.status_code == 200 else []
    ok(len(firms) == 1 and firms[0]["role"] == "owner" and not firms[0]["workspaces"]
       and fresh.get(f"/api/workspaces/{J}/documents").status_code == 404,
       "sign-up with the name 'Ledgerline Associates' creates a new empty firm, with no access to the existing one")

    print(f"\n{sum(RESULTS)}/{len(RESULTS)} checks passed")
    sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
    main()
