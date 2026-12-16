"""Upload acceptance: dedup by content, not by filename; clear rejections; limits."""
from app import config, db, ingest
from tests.conftest import FIX, make_pdf, owner_id, simple_pdf, ws


def _accept(name, data, wsname="Juniper Transit", fault=None):
    w = ws(wsname)
    return ingest.accept(db.connect(), w, owner_id(w), name, data, fault)


def test_same_bytes_twice_is_one_document(fresh):
    data = simple_pdf("dedup me")
    a = _accept("a.pdf", data)
    b = _accept("renamed-copy.pdf", data)
    assert a["status"] == "accepted" and b["status"] == "duplicate"
    assert b["document_id"] == a["document_id"]
    assert db.row(fresh, "SELECT COUNT(*) AS n FROM documents")["n"] == 1
    assert db.row(fresh, "SELECT COUNT(*) AS n FROM jobs")["n"] == 1


def test_same_filename_different_bytes_is_new_document(fresh):
    a = _accept("invoice.pdf", simple_pdf("version one"))
    b = _accept("invoice.pdf", simple_pdf("version two"))
    assert a["status"] == b["status"] == "accepted"
    assert a["document_id"] != b["document_id"]


def test_same_bytes_in_another_workspace_is_independent(fresh):
    data = simple_pdf("shared file")
    a = _accept("x.pdf", data, "Juniper Transit")
    b = _accept("x.pdf", data, "Meridian Venue Works")
    assert a["status"] == b["status"] == "accepted" and a["document_id"] != b["document_id"]


def test_rejections_are_explicit(fresh, monkeypatch):
    assert _accept("notes.txt", b"hello")["code"] == "unsupported_type"
    assert _accept("fake.pdf", b"MZ\x90\x00 not a pdf")["code"] == "unsupported_content"
    assert _accept("empty.pdf", b"")["code"] == "empty_file"
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 1000)
    r = _accept("big.pdf", simple_pdf("x" * 50) + b"%" * 2000)
    assert r["status"] == "rejected" and r["code"] == "too_large"
    assert db.row(fresh, "SELECT COUNT(*) AS n FROM documents")["n"] == 0


def test_type_is_checked_from_bytes_not_name(fresh):
    png = (FIX / "04_OCR_And_Recovery" / "03_scanned_invoice.png").read_bytes()
    assert _accept("scan.jpeg", png)["code"] == "type_mismatch"  # extension lies about the content
    r = _accept("scan.png", png)
    assert r["status"] == "accepted"
    assert db.row(fresh, "SELECT mime FROM documents WHERE id=?", r["document_id"])["mime"] == "image/png"


def test_workspace_pdf_limit(fresh, monkeypatch):
    monkeypatch.setattr(config, "MAX_PDFS_PER_WORKSPACE", 2)
    assert _accept("1.pdf", simple_pdf("1"))["status"] == "accepted"
    assert _accept("2.pdf", simple_pdf("2"))["status"] == "accepted"
    r = _accept("3.pdf", simple_pdf("3"))
    assert r["status"] == "rejected" and r["code"] == "workspace_pdf_limit"


def test_unknown_fault_rejected(fresh):
    assert _accept("f.pdf", make_pdf([(50, 50, "x")]), fault="drop_database")["code"] == "bad_fault"


def test_queue_caps_per_firm_and_overall(fresh, monkeypatch):
    monkeypatch.setattr(config, "MAX_QUEUED_JOBS_PER_FIRM", 2)
    monkeypatch.setattr(config, "MAX_QUEUED_JOBS_TOTAL", 3)
    assert [_accept(f"{i}.pdf", simple_pdf(f"note {i}"))["status"] for i in range(3)] == ["accepted", "accepted", "rejected"]
    assert _accept("x.pdf", simple_pdf("note x"))["code"] == "firm_queue_full"
    assert _accept("p.pdf", simple_pdf("pine 1"), "Pine Studio")["status"] == "accepted"  # other firm still has room
    assert _accept("q.pdf", simple_pdf("pine 2"), "Pine Studio")["code"] == "system_busy"
    assert db.row(fresh, "SELECT COUNT(*) AS n FROM documents")["n"] == 3  # rejected uploads leave no record
