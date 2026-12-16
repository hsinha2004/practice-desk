"""Background processing: status transitions, failure isolation, safe retries, lease recovery, fairness, ready-only search."""
import threading
import time

from app import config, db, ingest, worker
from app.search import answer, retrieve
from tests.conftest import FIX, H, drain, login, owner_id, simple_pdf, ws

CORRUPT = (FIX / "04_OCR_And_Recovery" / "corrupted_invoice_expected_failure.pdf").read_bytes()
TEXT_INVOICE = (FIX / "04_OCR_And_Recovery" / "01_text_invoice.pdf").read_bytes()


def _accept(name, data, wsname="Juniper Transit", fault=None):
    w = ws(wsname)
    r = ingest.accept(db.connect(), w, owner_id(w), name, data, fault)
    assert r["status"] == "accepted", r
    return r["document_id"]


def _doc(i):
    return db.row(db.connect(), "SELECT * FROM documents WHERE id=?", i)


def _events(i):
    return [e["event"] for e in db.rows(db.connect(), "SELECT event FROM job_events WHERE document_id=? ORDER BY id", i)]


def _chunks(i):
    c = db.connect()
    return (db.row(c, "SELECT COUNT(*) AS n FROM chunks WHERE document_id=?", i)["n"],
            db.row(c, "SELECT COUNT(*) AS n FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE document_id=?)", i)["n"],
            db.row(c, "SELECT COUNT(*) AS n FROM chunks_fts")["n"] - db.row(c, "SELECT COUNT(*) AS n FROM chunks")["n"])


def test_happy_path_transitions(fresh):
    d = _accept("jt.pdf", TEXT_INVOICE)
    assert _doc(d)["status"] == "queued"
    j = worker.claim(fresh, "t1")
    assert _doc(d)["status"] == "processing" and _doc(d)["stage"] == "extract"
    worker.run_job(fresh, j)
    doc = _doc(d)
    assert doc["status"] == "ready" and doc["page_count"] == 1 and doc["ready_at"]
    assert _events(d) == ["queued", "started", "extracted", "index_written", "ready"]
    n, nf, orphans = _chunks(d)
    assert n > 0 and n == nf and orphans == 0


def test_bad_file_fails_without_blocking_others(fresh):
    bad = _accept("broken.pdf", CORRUPT)
    good = _accept("jt.pdf", TEXT_INVOICE)
    drain()
    b, g = _doc(bad), _doc(good)
    assert b["status"] == "failed" and b["failed_stage"] == "extraction" and b["error_code"] == "unreadable_pdf"
    assert db.row(fresh, "SELECT attempts FROM jobs WHERE document_id=?", bad)["attempts"] == 1  # permanent: no pointless retries
    assert g["status"] == "ready"


def test_transient_extraction_error_recovers(fresh):
    d = _accept("jt.pdf", TEXT_INVOICE, fault="extract_transient_once")
    drain()
    assert _doc(d)["status"] == "ready"
    ev = _events(d)
    assert ev.count("retry_scheduled") == 1 and ev.count("started") == 2
    assert db.row(fresh, "SELECT attempts FROM jobs WHERE document_id=?", d)["attempts"] == 2


def test_index_retry_does_not_duplicate_output(fresh):
    clean = _accept("jt.pdf", TEXT_INVOICE, "Meridian Venue Works")
    flaky = _accept("jt.pdf", TEXT_INVOICE, "Juniper Transit", fault="index_transient_once")
    drain()
    assert _doc(flaky)["status"] == "ready"
    ev = _events(flaky)
    assert ev.count("index_written") == 2 and "extraction_reused" in ev  # second attempt reused the saved extraction
    assert _chunks(flaky) == _chunks(clean)  # partial first write was replaced, not appended
    facts = db.row(fresh, "SELECT COUNT(*) AS n FROM facts WHERE document_id=?", flaky)["n"]
    assert facts == db.row(fresh, "SELECT COUNT(*) AS n FROM facts WHERE document_id=?", clean)["n"]


def test_retry_limit_then_manual_retry(fresh, client):
    d = _accept("jt.pdf", TEXT_INVOICE, fault="index_transient_always")
    drain()
    doc = _doc(d)
    assert doc["status"] == "failed" and doc["failed_stage"] == "indexing"
    job = db.row(fresh, "SELECT * FROM jobs WHERE document_id=?", d)
    assert job["attempts"] == config.MAX_ATTEMPTS and job["state"] == "failed"
    # never searchable while failed, even though chunks were written
    w = ws("Juniper Transit")
    assert not [p for p in retrieve.search(fresh, w, "Northbay Supplies handling")["passages"] if p["document_id"] == d]
    # the Retry button: clears the simulated fault, resets the attempt budget, resumes at indexing
    login(client, "priya@ledgerline.test")
    r = client.post(f"/api/workspaces/{w['id']}/documents/{d}/retry", headers=H)
    assert r.status_code == 200, r.text
    assert client.post(f"/api/workspaces/{w['id']}/documents/{d}/retry", headers=H).status_code == 409  # only Failed can be retried
    drain()
    assert _doc(d)["status"] == "ready"
    assert _events(d)[-4:] == ["started", "extraction_reused", "index_written", "ready"]
    assert _chunks(d)[2] == 0  # earlier failed index attempts left no orphan FTS rows


def test_slow_page_keeps_its_lease(fresh, monkeypatch):
    """One page slower than the whole lease must not be handed to a second worker while the first still runs."""
    monkeypatch.setattr(config, "LEASE_SECONDS", 1.5)  # heartbeat every 0.5 s
    from app.extract import pipeline
    real = pipeline.extract
    monkeypatch.setattr(pipeline, "extract", lambda *a, **k: (time.sleep(3), real(*a, **k))[1])  # no progress for 2x the lease
    d = _accept("jt.pdf", TEXT_INVOICE)
    j = worker.claim(fresh, "slow-but-alive")
    t = threading.Thread(target=lambda: (worker.run_job(db.connect(), j), db.reset_connection()))
    t.start()
    time.sleep(2.5)  # past the original lease expiry
    worker.recover_expired(fresh)
    assert db.row(fresh, "SELECT state, lease_owner FROM jobs WHERE id=?", j["id"]) == {"state": "running", "lease_owner": "slow-but-alive"}
    t.join(30)
    assert _doc(d)["status"] == "ready" and "lease_expired" not in _events(d)


def test_expired_lease_is_recovered(fresh):
    d = _accept("jt.pdf", TEXT_INVOICE)
    j = worker.claim(fresh, "crashed-worker")
    assert j and _doc(d)["status"] == "processing"
    fresh.execute("UPDATE jobs SET lease_expires_at=? WHERE id=?", (db.now() - 1, j["id"]))  # worker died mid-job
    worker.recover_expired(fresh)
    assert db.row(fresh, "SELECT state FROM jobs WHERE id=?", j["id"])["state"] == "retry_wait"
    drain()
    assert _doc(d)["status"] == "ready" and "lease_expired" in _events(d)


def test_late_worker_cannot_publish_after_losing_lease(fresh):
    d = _accept("jt.pdf", TEXT_INVOICE)
    j = worker.claim(fresh, "slow-worker")
    fresh.execute("UPDATE jobs SET lease_owner='someone-else' WHERE id=?", (j["id"],))  # lease was taken over
    worker.run_job(fresh, j)
    assert _doc(d)["status"] != "ready"


def test_processing_documents_are_not_searchable(fresh):
    w = ws("Juniper Transit")
    ready = _accept("jt.pdf", TEXT_INVOICE)
    drain()
    pending = _accept("note.pdf", simple_pdf("Northbay Supplies handling note pending"))
    j = worker.claim(fresh, "t1")
    hits = {p["document_id"] for p in retrieve.search(fresh, w, "Northbay Supplies handling")["passages"]}
    assert ready in hits and pending not in hits
    note = answer.scope(fresh, w)["note"]
    assert "1 ready" in note.lower() or "searched 1" in note.lower()
    assert "processing" in note.lower()
    worker.run_job(fresh, j)
    hits = {p["document_id"] for p in retrieve.search(fresh, w, "Northbay Supplies handling note pending")["passages"]}
    assert pending in hits


def test_fair_claiming_across_firms(fresh):
    for i in range(3):
        _accept(f"a{i}.pdf", simple_pdf(f"firm a {i}"), "Juniper Transit")
    _accept("b.pdf", simple_pdf("firm b"), "Pine Studio")
    first = worker.claim(fresh, "w1")
    second = worker.claim(fresh, "w2")  # firm A is at its concurrency cap, so firm B goes next
    third = worker.claim(fresh, "w3")
    assert first["firm_id"] != second["firm_id"]
    assert third is None  # both firms at cap (1 running each)


def test_prebuilt_extraction_only_for_identical_bytes(fresh, monkeypatch, tmp_path):
    import hashlib
    import json
    from app.extract import pipeline
    real = pipeline.extract
    pre = tmp_path / "prebuilt"
    pre.mkdir()
    (pre / f"{hashlib.sha256(TEXT_INVOICE).hexdigest()}.json").write_text(json.dumps(real(TEXT_INVOICE, "application/pdf")))
    monkeypatch.setattr(config, "PREBUILT_DIR", pre)
    calls = []
    monkeypatch.setattr(pipeline, "extract", lambda data, *a, **k: (calls.append(data), real(data, *a, **k))[1])
    a = _accept("jt.pdf", TEXT_INVOICE)
    b = _accept("note.pdf", simple_pdf("different bytes"))
    drain()
    assert _doc(a)["status"] == _doc(b)["status"] == "ready"
    assert len(calls) == 1 and calls[0] != TEXT_INVOICE  # only the unknown file ran the pipeline
    detail = db.row(fresh, "SELECT detail FROM job_events WHERE document_id=? AND event='extracted'", a)["detail"]
    assert "made at image build" in detail
    assert retrieve.search(fresh, ws("Juniper Transit"), "Dock labels")["passages"]  # indexed and searchable as usual


def test_ocr_disabled_fails_scans_at_once_but_keeps_text_pdfs(fresh, monkeypatch):
    monkeypatch.setattr(config, "OCR_ENABLED", False)
    scan = _accept("scan.png", (FIX / "04_OCR_And_Recovery" / "03_scanned_invoice.png").read_bytes())
    text = _accept("jt.pdf", TEXT_INVOICE)
    drain()
    d = _doc(scan)
    assert (d["status"], d["failed_stage"], d["error_code"]) == ("failed", "extraction", "ocr_disabled")
    assert db.row(fresh, "SELECT attempts FROM jobs WHERE document_id=?", scan)["attempts"] == 1  # permanent: no retries
    assert _doc(text)["status"] == "ready"


def test_committed_prebuilt_outputs_are_current():
    """prebuilt/ must match the pipeline version and cover every bundled fixture the pipeline accepts."""
    import hashlib
    import json
    pre = config.ROOT / "prebuilt"
    files = {p.stem: json.loads(p.read_text()) for p in pre.glob("*.json")}
    assert files and all(ex["pipeline_version"] == config.PIPELINE_VERSION for ex in files.values()), \
        "stale prebuilt/: run python -m scripts.prebuild prebuilt (in the Docker image) after bumping PIPELINE_VERSION"
    fixtures = [p for p in config.FIXTURES_DIR.rglob("*") if p.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg")]
    missing = [p.name for p in fixtures if hashlib.sha256(p.read_bytes()).hexdigest() not in files]
    assert missing == ["corrupted_invoice_expected_failure.pdf"]
