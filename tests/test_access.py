"""Tenant and role boundaries, checked over HTTP like a browser would."""
import pytest
from fastapi.testclient import TestClient

from app import db, ingest
from app.main import app
from tests.conftest import FIX, H, drain, login, owner_id, ws


@pytest.fixture()
def juniper_doc(fresh):
    w = ws("Juniper Transit")
    r = ingest.accept(db.connect(), w, owner_id(w), "jt.pdf", (FIX / "04_OCR_And_Recovery" / "01_text_invoice.pdf").read_bytes())
    drain()
    return w, r["document_id"]


def _urls(w, d):
    base = f"/api/workspaces/{w['id']}"
    return [base, f"{base}/documents", f"{base}/documents/{d}", f"{base}/documents/{d}/extraction", f"{base}/documents/{d}/file",
            f"{base}/documents/{d}/pages/1.png", f"{base}/chat", f"{base}/search?q=handling", f"{base}/export.json"]


def _as(email):
    c = TestClient(app)
    c.__enter__()
    return login(c, email)


@pytest.mark.parametrize("email", ["meera@ledgerline.test",      # same firm, not assigned to Juniper
                                   "sam@harbourview.test"])       # different firm
def test_denied_users_get_404_everywhere(juniper_doc, email):
    w, d = juniper_doc
    c = _as(email)
    for u in _urls(w, d):
        assert c.get(u).status_code == 404, u
    assert c.post(f"/api/workspaces/{w['id']}/ask", json={"question": "Who supplied our steel?"}, headers=H).status_code == 404
    assert c.post(f"/api/workspaces/{w['id']}/samples", json={"path": "x"}, headers=H).status_code == 404
    assert c.post(f"/api/workspaces/{w['id']}/documents/{d}/retry", headers=H).status_code == 404
    assert w["id"] not in str(c.get("/api/me").json())


@pytest.mark.parametrize("email", ["priya@ledgerline.test", "arjun@ledgerline.test", "ops@junipertransit.test"])
def test_allowed_users_can_read(juniper_doc, email):
    w, d = juniper_doc
    c = _as(email)
    for u in _urls(w, d):
        assert c.get(u).status_code == 200, u
    r = c.post(f"/api/workspaces/{w['id']}/ask", json={"question": "What is the handling charge?"}, headers=H)
    assert r.status_code == 200 and r.json()["workspace"]["id"] == w["id"]


def test_document_id_from_other_workspace_is_404(juniper_doc):
    w, d = juniper_doc
    other = ws("Cedar Fulfilment")  # arjun is assigned to both; the id still must not cross workspaces
    c = _as("arjun@ledgerline.test")
    assert c.get(f"/api/workspaces/{other['id']}/documents/{d}").status_code == 404
    assert c.post(f"/api/workspaces/{other['id']}/ask", json={"question": "x total", "document_id": d}, headers=H).status_code == 404


def test_client_user_cannot_administer(juniper_doc):
    w, _ = juniper_doc
    c = _as("ops@junipertransit.test")
    assert c.get(f"/api/firms/{w['firm_id']}/members").status_code in (403, 404)
    assert c.post(f"/api/firms/{w['firm_id']}/workspaces", json={"name": "Sneaky"}, headers=H).status_code in (403, 404)
    assert c.post(f"/api/firms/{w['firm_id']}/invites", json={"email": "x@y.test"}, headers=H).status_code in (403, 404)


def test_chat_history_is_per_workspace(juniper_doc):
    w, _ = juniper_doc
    cedar = ws("Cedar Fulfilment")
    c = _as("arjun@ledgerline.test")
    c.post(f"/api/workspaces/{w['id']}/ask", json={"question": "What is the handling charge?"}, headers=H)
    assert len(c.get(f"/api/workspaces/{w['id']}/chat").json()["messages"]) == 1
    assert c.get(f"/api/workspaces/{cedar['id']}/chat").json()["messages"] == []


def test_signup_creates_isolated_firm(client):
    r = client.post("/api/auth/signup", json={"email": "new@practice.test", "password": "longenough1", "firm_name": "Ledgerline Associates"}, headers=H)
    assert r.status_code == 200
    me = client.get("/api/me").json()
    assert len(me["firms"]) == 1 and me["firms"][0]["role"] == "owner" and me["firms"][0]["workspaces"] == []
    ledger = db.row(db.connect(), "SELECT id FROM firms WHERE name='Ledgerline Associates' ORDER BY created_at LIMIT 1")["id"]
    assert me["firms"][0]["id"] != ledger  # same name, separate tenant
    assert client.get(f"/api/workspaces/{ws('Juniper Transit')['id']}").status_code == 404


def test_invite_flow_grants_only_the_invited_workspace(client):
    login(client, "priya@ledgerline.test")
    w = ws("Cedar Fulfilment")
    tok = client.post(f"/api/firms/{w['firm_id']}/invites", json={"email": "c@cedar.test", "role": "client", "workspace_id": w["id"]}, headers=H).json()["invite_token"]
    client.post("/api/auth/logout", headers=H)
    bad = client.post("/api/auth/signup", json={"email": "wrong@cedar.test", "password": "longenough1", "invite_token": tok}, headers=H)
    assert bad.status_code == 400
    ok = client.post("/api/auth/signup", json={"email": "c@cedar.test", "password": "longenough1", "invite_token": tok}, headers=H)
    assert ok.status_code == 200
    names = [x["name"] for f in client.get("/api/me").json()["firms"] for x in f["workspaces"]]
    assert names == ["Cedar Fulfilment"]
    assert client.get(f"/api/workspaces/{ws('Juniper Transit')['id']}").status_code == 404


def test_csrf_header_required_and_auth_required(client):
    assert client.post("/api/auth/login", json={"email": "priya@ledgerline.test", "password": "x"}).status_code == 403
    assert client.get("/api/me").status_code == 401
    assert client.get(f"/api/workspaces/{ws('Juniper Transit')['id']}/documents").status_code == 401
