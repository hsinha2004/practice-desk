"""HTTP API + static UI. See LLD/api.md for the contract.

Tenant rule enforced here: every route under /api/workspaces/{ws} calls auth.require_workspace() first, and
every SQL statement that reads documents, chunks, facts, chat or cache rows also filters on that workspace id
and its firm id. Document ids from another workspace therefore resolve to 404 even if guessed.
"""
import io
import json
import logging
import os
import tempfile
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import auth, config, db, ingest
from app.search import answer

log = logging.getLogger("practice_desk.api")


@asynccontextmanager
async def lifespan(_app):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init()
    if config.SEED_DEMO:
        from app import seed
        seed.ensure_demo()
    yield


app = FastAPI(title="Practice Desk API", version="1.0", docs_url="/api/docs", openapi_url="/api/openapi.json", lifespan=lifespan)
WEB = config.ROOT / "web"
CSRF_HEADER = "x-requested-with"
_login_attempts = {}  # key -> deque of attempt times; empty keys are dropped


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if request.headers.get(CSRF_HEADER) != "practice-desk":
            return JSONResponse({"detail": "Missing X-Requested-With: practice-desk header (CSRF protection)"}, status_code=403)
        # Reject oversized bodies before the multipart parser spools them to disk.
        limit = config.MAX_FILES_PER_BATCH * config.MAX_UPLOAD_BYTES + 64 * 1024
        size = request.headers.get("content-length")
        if size is None and request.headers.get("transfer-encoding"):
            return JSONResponse({"detail": "Content-Length is required"}, status_code=411)
        if size is not None and (not size.isdigit() or int(size) > limit):
            return JSONResponse({"detail": f"Request too large: at most {config.MAX_FILES_PER_BATCH} files of "
                                           f"{config.MAX_UPLOAD_BYTES // 1048576} MB per upload"}, status_code=413)
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                                               "script-src 'self'; frame-ancestors 'self'")
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def conn():
    return db.connect()


def user_dep(request: Request):
    return auth.current_user(request)


def _set_cookie(resp, token):
    resp.set_cookie(auth.COOKIE, token, httponly=True, samesite="lax", secure=config.SECURE_COOKIES,
                    max_age=config.SESSION_DAYS * 86400, path="/")


def _rate_limit(key, record=True):
    """At most 10 recorded attempts per key in 5 minutes. Login records only failures, so shared demo accounts are not locked out."""
    t = time.time()
    q = _login_attempts.get(key) or deque()
    while q and q[0] < t - 300:
        q.popleft()
    if len(q) >= 10:
        raise HTTPException(429, "Too many attempts; wait a few minutes")
    if record:
        q.append(t)
    if q:
        _login_attempts[key] = q
    else:
        _login_attempts.pop(key, None)


# ------------------------------------------------------------------ auth & onboarding
@app.post("/api/auth/signup")
def signup(body: dict = Body(...)):
    """Self-serve sign-up. Without an invite token this ALWAYS creates a new, empty firm owned by the caller;
    it can never join an existing firm. With a valid invite token it joins only the inviting firm, with the
    invited role, and only if the email matches the invite."""
    email = (body.get("email") or "").strip().lower()
    name = (body.get("name") or "").strip() or email.split("@")[0]
    pw = body.get("password") or ""
    if "@" not in email or len(email) > 200:
        raise HTTPException(400, "Enter a valid email address")
    if len(pw) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")
    c = conn()
    _rate_limit("signup:" + email)
    invite = None
    if body.get("invite_token"):
        invite = db.row(c, "SELECT * FROM invites WHERE token_hash=? AND accepted_at IS NULL AND expires_at > ?",
                        auth.invite_hash(body["invite_token"]), db.now())
        if not invite or invite["email"].lower() != email:
            raise HTTPException(400, "Invite is invalid, expired, or for a different email")
    if db.row(c, "SELECT 1 AS x FROM users WHERE email=?", email):
        raise HTTPException(409, "An account with this email exists; sign in instead")
    uid, t = db.new_id("usr"), db.now()
    with db.tx(c):
        c.execute("INSERT INTO users VALUES (?,?,?,?,?)", (uid, email, name, auth.hash_password(pw), t))
        if invite:
            _accept_invite_tx(c, invite, uid)
        else:
            fid = db.new_id("firm")
            firm_name = (body.get("firm_name") or "").strip() or f"{name}'s practice"
            c.execute("INSERT INTO firms VALUES (?,?,?)", (fid, firm_name[:120], t))
            c.execute("INSERT INTO memberships VALUES (?,?,?,?)", (fid, uid, "owner", t))
        token = auth.create_session(c, uid)
    resp = JSONResponse({"ok": True, "user_id": uid})
    _set_cookie(resp, token)
    return resp


def _accept_invite_tx(c, invite, uid):
    t = db.now()
    c.execute("INSERT OR IGNORE INTO memberships VALUES (?,?,?,?)", (invite["firm_id"], uid, invite["role"], t))
    if invite["workspace_id"]:
        c.execute("INSERT OR IGNORE INTO assignments VALUES (?,?,?)", (invite["workspace_id"], uid, t))
    c.execute("UPDATE invites SET accepted_at=? WHERE token_hash=?", (t, invite["token_hash"]))


@app.post("/api/auth/login")
def login(body: dict = Body(...)):
    email = (body.get("email") or "").strip().lower()
    _rate_limit("login:" + email, record=False)
    c = conn()
    u = db.row(c, "SELECT * FROM users WHERE email=?", email)
    if not u or not auth.verify_password(body.get("password") or "", u["password_hash"]):
        _rate_limit("login:" + email)
        raise HTTPException(401, "Wrong email or password")
    with db.tx(c):
        token = auth.create_session(c, u["id"])
    resp = JSONResponse({"ok": True})
    _set_cookie(resp, token)
    return resp


@app.post("/api/auth/logout")
def logout(request: Request):
    c = conn()
    with db.tx(c):
        auth.drop_session(c, request.cookies.get(auth.COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.get("/api/me")
def me(user=Depends(user_dep)):
    c = conn()
    firms = db.rows(c, """SELECT f.id, f.name, m.role FROM memberships m JOIN firms f ON f.id = m.firm_id
                          WHERE m.user_id=? ORDER BY f.name""", user["id"])
    ws = auth.accessible_workspaces(c, user)
    for f in firms:
        f["workspaces"] = [{"id": w["id"], "name": w["name"]} for w in ws if w["firm_id"] == f["id"]]
    return {"user": user, "firms": firms, "ocr_enabled": config.OCR_ENABLED}


@app.post("/api/invites/{token}/accept")
def accept_invite(token: str, user=Depends(user_dep)):
    c = conn()
    inv = db.row(c, "SELECT * FROM invites WHERE token_hash=? AND accepted_at IS NULL AND expires_at > ?", auth.invite_hash(token), db.now())
    if not inv or inv["email"].lower() != user["email"].lower():
        raise HTTPException(400, "Invite is invalid, expired, or addressed to a different email")
    with db.tx(c):
        _accept_invite_tx(c, inv, user["id"])
    return {"ok": True, "firm_id": inv["firm_id"]}


# ------------------------------------------------------------------ firm administration
@app.get("/api/firms/{firm_id}/members")
def members(firm_id: str, user=Depends(user_dep)):
    c = conn()
    auth.require_firm_role(c, user, firm_id, auth.MANAGER_ROLES)
    ms = db.rows(c, """SELECT u.id, u.email, u.name, m.role FROM memberships m JOIN users u ON u.id = m.user_id
                       WHERE m.firm_id=? ORDER BY m.role, u.name""", firm_id)
    ws = db.rows(c, "SELECT id, name FROM workspaces WHERE firm_id=? ORDER BY name", firm_id)
    asg = db.rows(c, """SELECT a.workspace_id, a.user_id FROM assignments a JOIN workspaces w ON w.id = a.workspace_id
                        WHERE w.firm_id=?""", firm_id)
    invites = db.rows(c, """SELECT email, role, workspace_id, created_at, expires_at FROM invites
                            WHERE firm_id=? AND accepted_at IS NULL AND expires_at > ?""", firm_id, db.now())
    for m in ms:
        m["workspace_ids"] = [a["workspace_id"] for a in asg if a["user_id"] == m["id"]]
    return {"members": ms, "workspaces": ws, "pending_invites": invites}


@app.post("/api/firms/{firm_id}/workspaces")
def create_workspace(firm_id: str, body: dict = Body(...), user=Depends(user_dep)):
    c = conn()
    auth.require_firm_role(c, user, firm_id, auth.MANAGER_ROLES)
    name = (body.get("name") or "").strip()
    if not name or len(name) > 120:
        raise HTTPException(400, "Workspace name is required (max 120 characters)")
    wid = db.new_id("ws")
    with db.tx(c):
        c.execute("INSERT INTO workspaces (id, firm_id, name, created_at) VALUES (?,?,?,?)", (wid, firm_id, name, db.now()))
    return {"id": wid, "name": name}


@app.put("/api/firms/{firm_id}/workspaces/{ws_id}/assignments/{user_id}")
def set_assignment(firm_id: str, ws_id: str, user_id: str, body: dict = Body(...), user=Depends(user_dep)):
    c = conn()
    auth.require_firm_role(c, user, firm_id, auth.MANAGER_ROLES)
    if not db.row(c, "SELECT 1 AS x FROM workspaces WHERE id=? AND firm_id=?", ws_id, firm_id):
        raise HTTPException(404, "Client workspace not found")
    if not db.row(c, "SELECT 1 AS x FROM memberships WHERE firm_id=? AND user_id=?", firm_id, user_id):
        raise HTTPException(404, "That person is not a member of this firm")
    with db.tx(c):
        if body.get("assigned", True):
            c.execute("INSERT OR IGNORE INTO assignments VALUES (?,?,?)", (ws_id, user_id, db.now()))
        else:
            c.execute("DELETE FROM assignments WHERE workspace_id=? AND user_id=?", (ws_id, user_id))
    return {"ok": True}


@app.post("/api/firms/{firm_id}/invites")
def invite(firm_id: str, body: dict = Body(...), user=Depends(user_dep)):
    c = conn()
    my_role = auth.require_firm_role(c, user, firm_id, auth.MANAGER_ROLES)
    email = (body.get("email") or "").strip().lower()
    role = body.get("role") or "accountant"
    if "@" not in email:
        raise HTTPException(400, "Enter a valid email")
    if role not in ("admin", "accountant", "client") or (role == "admin" and my_role != "owner"):
        raise HTTPException(400, "Role must be accountant or client (admins can only be invited by the owner)")
    wsid = body.get("workspace_id")
    if role == "client" and not wsid:
        raise HTTPException(400, "A client user must be invited into one client workspace")
    if wsid and not db.row(c, "SELECT 1 AS x FROM workspaces WHERE id=? AND firm_id=?", wsid, firm_id):
        raise HTTPException(404, "Client workspace not found")
    token, th = auth.new_invite_token()
    with db.tx(c):
        c.execute("INSERT INTO invites VALUES (?,?,?,?,?,?,?,?,NULL)",
                  (th, firm_id, email, role, wsid, user["id"], db.now(), db.now() + 7 * 86400))
    return {"invite_token": token, "invite_path": f"/#/invite/{token}", "expires_in_days": 7,
            "note": "Share this link with the invitee; it works only for this email address."}


# ------------------------------------------------------------------ documents
def _ws(c, user, ws_id):
    return auth.require_workspace(c, user, ws_id)


def _doc(c, ws, doc_id):
    d = db.row(c, "SELECT * FROM documents WHERE id=? AND workspace_id=? AND firm_id=?", doc_id, ws["id"], ws["firm_id"])
    if not d:
        raise HTTPException(404, "Document not found")
    return d


def _doc_out(d, job=None):
    out = {k: d[k] for k in ("id", "filename", "mime", "size_bytes", "sha256", "status", "stage", "failed_stage", "error_code",
                             "error_message", "pages_total", "pages_done", "page_count", "doc_type", "title", "created_at",
                             "updated_at", "ready_at")}
    out["summary"] = json.loads(d["summary_json"]) if d.get("summary_json") else None
    if job:
        out["job"] = {k: job[k] for k in ("id", "state", "stage", "attempts", "max_attempts", "next_run_at", "last_error", "fault")}
    out["status_label"] = _status_label(d, job)
    return out


def _status_label(d, job):
    if d["status"] == "processing":
        if job and job["state"] == "retry_wait":
            return f"Processing - retry {job['attempts'] + 1}/{job['max_attempts']} scheduled"
        stage = "extracting" if d["stage"] == "extract" else "indexing"
        pages = f" ({d['pages_done']}/{d['pages_total']} pages)" if d["stage"] == "extract" and d["pages_total"] else ""
        return f"Processing - {stage}{pages}"
    if d["status"] == "failed":
        return f"Failed in {d['failed_stage']}"
    return d["status"].capitalize()


@app.get("/api/workspaces/{ws_id}")
def workspace(ws_id: str, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    counts = {r["status"]: r["n"] for r in db.rows(c, "SELECT status, COUNT(*) AS n FROM documents WHERE workspace_id=? GROUP BY status", ws_id)}
    return {**ws, "counts": counts}


@app.post("/api/workspaces/{ws_id}/documents", status_code=202)
def upload(ws_id: str, files: list[UploadFile] = File(...), simulate: str = Form(None), user=Depends(user_dep)):
    # Plain def: hashing and writing up to 20 x 25 MB runs in the thread pool, not on the event loop.
    c = conn()
    ws = _ws(c, user, ws_id)
    if len(files) > config.MAX_FILES_PER_BATCH:
        raise HTTPException(400, f"At most {config.MAX_FILES_PER_BATCH} files per batch")
    results = []
    for f in files:
        data = f.file.read(config.MAX_UPLOAD_BYTES + 1)
        results.append(ingest.accept(c, ws, user["id"], f.filename or "upload", data, simulate or None))
    return {"workspace_id": ws_id, "results": results}


@app.get("/api/samples")
def samples(user=Depends(user_dep)):
    root = config.FIXTURES_DIR
    files = sorted(str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*") if p.suffix.lower() in ingest.ALLOWED_EXT)
    return {"samples": files}


@app.post("/api/workspaces/{ws_id}/samples", status_code=202)
def import_sample(ws_id: str, body: dict = Body(...), user=Depends(user_dep)):
    """Convenience for reviewers: push a bundled demo fixture through the normal upload path."""
    c = conn()
    ws = _ws(c, user, ws_id)
    allowed = set(samples(user)["samples"])
    name = body.get("path")
    if name not in allowed:
        raise HTTPException(404, "Unknown sample")
    data = (config.FIXTURES_DIR / name).read_bytes()
    return {"workspace_id": ws_id, "results": [ingest.accept(c, ws, user["id"], Path(name).name, data, body.get("simulate") or None)]}


@app.get("/api/workspaces/{ws_id}/documents")
def list_documents(ws_id: str, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    docs = db.rows(c, "SELECT * FROM documents WHERE workspace_id=? AND firm_id=? ORDER BY created_at DESC", ws["id"], ws["firm_id"])
    jobs = {j["document_id"]: j for j in db.rows(c, "SELECT * FROM jobs WHERE workspace_id=?", ws["id"])}
    return {"workspace": {"id": ws["id"], "name": ws["name"], "firm_id": ws["firm_id"], "firm_name": ws["firm_name"],
                          "index_version": ws["index_version"]},
            "documents": [_doc_out(d, jobs.get(d["id"])) for d in docs]}


@app.get("/api/workspaces/{ws_id}/documents/{doc_id}")
def get_document(ws_id: str, doc_id: str, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    d = _doc(c, ws, doc_id)
    job = db.row(c, "SELECT * FROM jobs WHERE document_id=?", doc_id)
    out = _doc_out(d, job)
    out["events"] = db.rows(c, "SELECT at, event, detail FROM job_events WHERE document_id=? ORDER BY id", doc_id)
    out["chunks"] = db.row(c, "SELECT COUNT(*) AS n FROM chunks WHERE document_id=?", doc_id)["n"]
    return out


@app.get("/api/workspaces/{ws_id}/documents/{doc_id}/extraction")
def get_extraction(ws_id: str, doc_id: str, download: int = 0, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    d = _doc(c, ws, doc_id)
    ex = _extraction(d)
    if ex is None:
        raise HTTPException(409, f"No extraction output yet (status: {d['status']})")
    ex["document_id"], ex["filename"] = d["id"], d["filename"]
    ex["export"] = {"schema": "practice-desk/extraction@1", "document_id": d["id"], "workspace_id": ws["id"], "firm_id": ws["firm_id"],
                    "status": d["status"], "exported_at": db.now(),
                    "coordinates": "bbox = [x0, y0, x1, y1] in page units (PDF points, or pixels for image uploads), origin top-left; page numbers are 1-based"}
    for p in ex["pages"]:
        p.pop("rows", None)  # internal grouping aid; blocks/tables carry the same text with boxes
    return JSONResponse(ex, headers=_attachment(f'{Path(d["filename"]).stem}.extraction.json') if download else None)


def _attachment(filename):
    """Content-Disposition for any file name: headers are Latin-1, so non-ASCII names go in RFC 5987 form."""
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}


def _extraction(d):
    p = config.extraction_path(d["id"])
    return json.loads(p.read_text()) if p.exists() else None


@app.get("/api/workspaces/{ws_id}/documents/{doc_id}/file")
def get_file(ws_id: str, doc_id: str, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    d = _doc(c, ws, doc_id)
    return FileResponse(config.DATA_DIR / d["storage_path"], media_type=d["mime"], filename=d["filename"],
                        content_disposition_type="inline")


@app.get("/api/workspaces/{ws_id}/documents/{doc_id}/pages/{page}.png")
def page_image(ws_id: str, doc_id: str, page: int, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    d = _doc(c, ws, doc_id)
    out = config.DATA_DIR / "renders" / d["id"] / f"{page}.png"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        pages = (_extraction(d) or {}).get("pages", [])
        rotation = pages[page - 1]["rotation_applied"] if 1 <= page <= len(pages) else 0
        _render(config.DATA_DIR / d["storage_path"], d["mime"], page, rotation, out)
    return FileResponse(out, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


def _render(src, mime, page, rotation, out):
    from PIL import Image
    if mime == "application/pdf":
        from app.extract.pipeline import open_pdf
        from app.errors import PermanentError
        try:
            doc = open_pdf(src.read_bytes())
        except PermanentError as e:
            raise HTTPException(409, str(e))
        if not 1 <= page <= doc.page_count:
            raise HTTPException(404, "No such page")
        pix = doc[page - 1].get_pixmap(dpi=110)
        im = Image.open(io.BytesIO(pix.tobytes("png")))
    else:
        if page != 1:
            raise HTTPException(404, "No such page")
        from PIL import ImageOps
        im = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
        im.thumbnail((1500, 1500))
    if rotation:
        im = im.rotate(-rotation, expand=True)
    # Write a private temp file, then rename: a concurrent viewer never reads a half-written PNG.
    fd, tmp = tempfile.mkstemp(dir=out.parent, suffix=".tmp")
    with os.fdopen(fd, "wb") as fh:
        im.save(fh, "PNG", optimize=True)
    try:
        os.replace(tmp, out)
    except OSError:  # another request just published the same page (Windows refuses to replace an open file)
        os.unlink(tmp)


@app.post("/api/workspaces/{ws_id}/documents/{doc_id}/retry")
def retry(ws_id: str, doc_id: str, user=Depends(user_dep)):
    """Manual retry of a Failed document. Resumes at the failed stage (a saved extraction is reused)."""
    c = conn()
    ws = _ws(c, user, ws_id)
    d = _doc(c, ws, doc_id)
    if d["status"] != "failed":
        raise HTTPException(409, f"Only failed documents can be retried (status: {d['status']})")
    t = db.now()
    with db.tx(c):
        c.execute("""UPDATE jobs SET state='queued', attempts=0, next_run_at=?, fault=NULL, last_error=NULL, updated_at=?,
                     finished_at=NULL WHERE document_id=?""", (t, t, doc_id))
        c.execute("UPDATE documents SET status='queued', error_message=NULL, error_code=NULL, failed_stage=NULL, updated_at=? WHERE id=?", (t, doc_id))
        job = db.row(c, "SELECT id, stage FROM jobs WHERE document_id=?", doc_id)
        c.execute("INSERT INTO job_events (job_id, document_id, at, event, detail) VALUES (?,?,?,?,?)",
                  (job["id"], doc_id, t, "manual_retry", f"requested by {user['email']}; resumes at stage {job['stage']}"))
    return {"ok": True}


# ------------------------------------------------------------------ chat / search / export
@app.post("/api/workspaces/{ws_id}/ask")
def ask(ws_id: str, body: dict = Body(...), user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    q = (body.get("question") or "").strip()
    if not q or len(q) > 1000:
        raise HTTPException(400, "Ask a question (up to 1000 characters)")
    doc_id = body.get("document_id") or None
    if doc_id:
        _doc(c, ws, doc_id)
    res = answer.ask(c, ws, q, doc_id)
    res["workspace"] = {"id": ws["id"], "name": ws["name"], "firm_id": ws["firm_id"], "firm_name": ws["firm_name"]}
    c.execute("INSERT INTO chat_messages (workspace_id, firm_id, user_id, question, document_id, answer_json, created_at) VALUES (?,?,?,?,?,?,?)",
              (ws["id"], ws["firm_id"], user["id"], q, doc_id, json.dumps(res), db.now()))
    return res


@app.get("/api/workspaces/{ws_id}/chat")
def chat_history(ws_id: str, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    msgs = db.rows(c, """SELECT id, question, document_id, answer_json, created_at FROM chat_messages
                         WHERE workspace_id=? AND firm_id=? AND user_id=? ORDER BY id DESC LIMIT 50""", ws["id"], ws["firm_id"], user["id"])
    return {"workspace_id": ws["id"], "messages": [{**{k: m[k] for k in ("id", "question", "document_id", "created_at")},
                                                    "answer": json.loads(m["answer_json"])} for m in reversed(msgs)]}


@app.get("/api/workspaces/{ws_id}/search")
def search(ws_id: str, q: str, document_id: str = None, user=Depends(user_dep)):
    """Raw ranked evidence (no answer composition): for integrations and debugging retrieval."""
    from app.search import retrieve
    c = conn()
    ws = _ws(c, user, ws_id)
    if document_id:
        _doc(c, ws, document_id)
    r = retrieve.search(c, ws, q, document_id)
    for p in r["passages"]:
        p.pop("sentences", None)
    return {"query": q, "concepts": [x["key"] for x in r["concepts"]], "missing": r["missing"], "results": r["passages"][:10],
            "scope": answer.scope(c, ws, document_id)}


@app.get("/api/workspaces/{ws_id}/export.json")
def export_workspace(ws_id: str, user=Depends(user_dep)):
    c = conn()
    ws = _ws(c, user, ws_id)
    docs = db.rows(c, "SELECT * FROM documents WHERE workspace_id=? AND firm_id=? ORDER BY created_at", ws["id"], ws["firm_id"])
    out = []
    for d in docs:
        item = _doc_out(d)
        ex = _extraction(d) if d["status"] == "ready" else None
        if ex:
            item.update({"parties": ex.get("parties"), "invoice": ex.get("invoice"), "warnings": ex.get("warnings"),
                         "review_flags": ex.get("review_flags")})
        out.append(item)
    return JSONResponse({"schema": "practice-desk/workspace-export@1", "firm": {"id": ws["firm_id"], "name": ws["firm_name"]},
                         "workspace": {"id": ws["id"], "name": ws["name"]}, "exported_at": db.now(), "documents": out},
                        headers=_attachment(f'{ws["name"]}.export.json'))


# ------------------------------------------------------------------ operations
@app.get("/api/health")
def health():
    c = conn()
    c.execute("SELECT 1")
    return {"ok": True, "pipeline_version": config.PIPELINE_VERSION, "answer_version": config.ANSWER_VERSION}


@app.get("/api/ops/metrics")
def metrics(user=Depends(user_dep)):
    """Backlog and latency signals for the caller's own firms (the HLD alerts use the same queries without the firm filter).
    Scoped so that a user of one firm learns nothing about another firm's activity."""
    c = conn()
    t = db.now()
    mine = "firm_id IN (SELECT firm_id FROM memberships WHERE user_id = ?)"
    uid = user["id"]
    jobs = {r["state"]: r["n"] for r in db.rows(c, f"SELECT state, COUNT(*) AS n FROM jobs WHERE {mine} GROUP BY state", uid)}
    oldest = db.row(c, f"SELECT MIN(created_at) AS t FROM jobs WHERE state IN ('queued','retry_wait') AND {mine}", uid)["t"]
    firms_running = db.row(c, f"SELECT COUNT(DISTINCT firm_id) AS n FROM jobs WHERE state='running' AND {mine}", uid)["n"]
    done = db.rows(c, f"SELECT finished_at - created_at AS s FROM jobs WHERE state='succeeded' AND {mine} ORDER BY finished_at DESC LIMIT 200", uid)
    logq = f"SELECT ms, cache_hit FROM query_log WHERE workspace_id IN (SELECT id FROM workspaces WHERE {mine}) ORDER BY id DESC LIMIT 500"
    recent = db.rows(c, logq, uid)
    q = sorted(r["ms"] for r in recent)
    hits = sum(r["cache_hit"] for r in recent) / len(recent) if recent else None

    def pct(xs, p):
        return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1) if xs else None
    turn = sorted(r["s"] for r in done)
    return {"scope": "your firms", "queue": {"by_state": jobs, "oldest_waiting_seconds": round(t - oldest, 1) if oldest else 0, "firms_with_running_jobs": firms_running,
                      "per_firm_concurrency_cap": config.FIRM_MAX_CONCURRENCY, "worker_threads_per_process": config.WORKER_THREADS},
            "processing_seconds": {"p50": pct(turn, 0.5), "p95": pct(turn, 0.95), "samples": len(turn)},
            "query_ms": {"p50": pct(q, 0.5), "p95": pct(q, 0.95), "samples": len(q)},
            "cache_hit_ratio": round(hits, 3) if hits is not None else None}


# ------------------------------------------------------------------ static UI
app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.api_route("/", methods=["GET", "HEAD"])  # HEAD: host and uptime probes
def index():
    return FileResponse(WEB / "index.html")
