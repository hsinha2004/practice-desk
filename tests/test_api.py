"""HTTP edge cases: download names, request size, login limiter, tenant-scoped metrics."""
from urllib.parse import quote

from app import config, db, ingest, main
from tests.conftest import FIX, H, drain, login, owner_id, ws

TEXT_INVOICE = (FIX / "04_OCR_And_Recovery" / "01_text_invoice.pdf").read_bytes()


def test_downloads_with_non_ascii_names(client):
    w = ws("Juniper Transit")
    d = ingest.accept(db.connect(), w, owner_id(w), "मुंबई \"bill\".pdf", TEXT_INVOICE)["document_id"]
    drain()
    login(client, "priya@ledgerline.test")
    r = client.get(f"/api/workspaces/{w['id']}/documents/{d}/extraction?download=1")
    assert r.status_code == 200 and r.json()["filename"] == "मुंबई \"bill\".pdf"
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''" + quote("मुंबई \"bill\".extraction.json")
    nw = client.post(f"/api/firms/{w['firm_id']}/workspaces", json={"name": "शर्मा Traders"}, headers=H).json()
    r = client.get(f"/api/workspaces/{nw['id']}/export.json")
    assert r.status_code == 200 and quote("शर्मा Traders.export.json") in r.headers["content-disposition"]


def test_oversized_request_rejected_before_parsing(client):
    login(client, "priya@ledgerline.test")
    w = ws("Juniper Transit")
    too_big = str(config.MAX_FILES_PER_BATCH * config.MAX_UPLOAD_BYTES + 10**6)
    r = client.post(f"/api/workspaces/{w['id']}/documents", files={"files": ("a.pdf", b"%PDF-1.4")},
                    headers={**H, "Content-Length": too_big})
    assert r.status_code == 413
    assert not db.rows(db.connect(), "SELECT id FROM documents WHERE workspace_id=?", w["id"])


def test_login_limiter_counts_failures_only(client, monkeypatch):
    monkeypatch.setattr(main, "_login_attempts", {})
    for _ in range(12):  # shared demo account: many correct logins in a row are fine
        login(client, "priya@ledgerline.test")
    bad = {"email": "priya@ledgerline.test", "password": "wrong"}
    assert [client.post("/api/auth/login", json=bad, headers=H).status_code for _ in range(11)] == [401] * 10 + [429]
    r = client.post("/api/auth/login", json={"email": "priya@ledgerline.test", "password": config.DEMO_PASSWORD}, headers=H)
    assert r.status_code == 429  # locked for 5 minutes after 10 failures, even with the right password
    assert "login:arjun@ledgerline.test" not in main._login_attempts


def test_metrics_cover_only_the_callers_firms(client):
    w = ws("Juniper Transit")
    ingest.accept(db.connect(), w, owner_id(w), "jt.pdf", TEXT_INVOICE)  # queued in Ledgerline
    login(client, "sam@harbourview.test")
    assert client.get("/api/ops/metrics").json()["queue"]["by_state"] == {}
    login(client, "priya@ledgerline.test")
    assert client.get("/api/ops/metrics").json()["queue"]["by_state"] == {"queued": 1}


def test_public_deploy_never_uses_the_default_demo_password(tmp_path, monkeypatch):
    import subprocess
    import sys
    code = "from app import config; print(repr(config.DEMO_PASSWORD))"
    env = {k: v for k, v in __import__("os").environ.items() if k != "PD_DEMO_PASSWORD"}
    out = subprocess.run([sys.executable, "-c", code], env={**env, "PD_SECURE_COOKIES": "1"}, capture_output=True, text=True,
                         cwd=config.ROOT, check=True).stdout.strip()
    assert out == "''"
    from app import seed
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DEMO_PASSWORD", "")
    db.reset_connection()
    db.init()
    assert seed.ensure_demo(with_files=False) is False
    assert db.row(db.connect(), "SELECT COUNT(*) AS n FROM users")["n"] == 0
    db.reset_connection()


def test_index_answers_head_probes(client):
    assert client.head("/").status_code == 200
    assert "frame-ancestors 'self'" in client.get("/").headers["content-security-policy"]
