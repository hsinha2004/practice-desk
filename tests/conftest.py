import os
import tempfile

# Settings are read at import time: point the app at a throwaway data dir before importing it.
os.environ.setdefault("PD_DATA_DIR", tempfile.mkdtemp(prefix="pd-test-"))
os.environ["PD_SEED_DEMO"] = "0"
os.environ["PD_DEMO_FAULTS"] = "1"

import pymupdf as fitz  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, seed, worker  # noqa: E402

FIX = config.FIXTURES_DIR
H = {"X-Requested-With": "practice-desk"}


@pytest.fixture()
def fresh(tmp_path, monkeypatch):
    """Empty database + seeded tenants (no documents) in an isolated data dir."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    db.reset_connection()
    db.init()
    seed.ensure_demo(with_files=False)
    yield db.connect()
    db.reset_connection()


def ws(name):
    return db.row(db.connect(), "SELECT w.*, f.name AS firm_name FROM workspaces w JOIN firms f ON f.id = w.firm_id WHERE w.name=?", name)


def owner_id(ws_row):
    return db.row(db.connect(), "SELECT user_id FROM memberships WHERE firm_id=? AND role='owner'", ws_row["firm_id"])["user_id"]


def make_pdf(lines, path=None):
    """lines: [(x, y, text)] on one A4 page -> PDF bytes (text layer, no OCR needed)."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for x, y, text in lines:
        page.insert_text((x, y), text, fontsize=10)
    data = doc.tobytes()
    if path:
        open(path, "wb").write(data)
    return data


def simple_pdf(text="Plain note"):
    return make_pdf([(50, 80, "NOTICE"), (50, 110, text)])


def login(client, email):
    r = client.post("/api/auth/login", json={"email": email, "password": config.DEMO_PASSWORD}, headers=H)
    assert r.status_code == 200, r.text
    return client


@pytest.fixture()
def client(fresh):
    with TestClient(__import__("app.main", fromlist=["app"]).app) as c:
        yield c


def drain():
    worker.drain(timeout=300)
