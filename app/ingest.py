"""Upload intake: cheap synchronous validation, content-hash de-duplication, durable storage, job creation.
The caller gets a stable document id + job id immediately; extraction and indexing run in the worker.

Dedup rule: identity is (workspace, SHA-256 of the bytes). The filename is metadata, never identity:
  * same bytes again in the same workspace -> the existing document is returned (duplicate=true), no new
    record, no new search hits. Checked inside a BEGIN IMMEDIATE transaction (writers take turns, across
    processes too) and backed by UNIQUE(workspace_id, sha256);
  * a different file with the same filename -> a new document;
  * the same bytes in a different workspace or firm -> an independent document (tenants never share records).
"""
import hashlib
import os
import uuid
from pathlib import Path

from app import config, db
from app.errors import PermanentError

MAGIC = [(b"%PDF-", "application/pdf", ".pdf"), (b"\x89PNG\r\n\x1a\n", "image/png", ".png"), (b"\xff\xd8\xff", "image/jpeg", ".jpg")]
ALLOWED_EXT = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
FAULTS = {"extract_transient_once", "index_transient_once", "index_transient_always"}


def sniff(data, filename):
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXT:
        raise PermanentError("unsupported_type", f"'{ext or 'no extension'}' is not supported; upload PDF, PNG or JPEG")
    if not data:
        raise PermanentError("empty_file", "The file is empty")
    if len(data) > config.MAX_UPLOAD_BYTES:
        raise PermanentError("too_large", f"File is {len(data) / 1048576:.1f} MB; the limit is {config.MAX_UPLOAD_BYTES // 1048576} MB")
    for magic, mime, _ in MAGIC:
        if data.startswith(magic):
            if mime != ALLOWED_EXT[ext]:
                raise PermanentError("type_mismatch", f"The extension says {ALLOWED_EXT[ext]} but the content is {mime}")
            return mime
    raise PermanentError("unsupported_content", "The content is not a PDF, PNG or JPEG file")


def _safe_name(name):
    base = os.path.basename(name.replace("\\", "/"))[:180]
    return "".join(c for c in base if c.isprintable()) or "upload"


def accept(conn, ws, user_id, filename, data, fault=None):
    """Validate and enqueue one file. Returns a result dict; never raises for user errors."""
    filename = _safe_name(filename)
    try:
        mime = sniff(data, filename)
    except PermanentError as e:
        return {"filename": filename, "status": "rejected", "code": e.code, "reason": str(e)}
    if fault and (not config.DEMO_FAULTS or fault not in FAULTS):
        return {"filename": filename, "status": "rejected", "code": "bad_fault", "reason": "unknown or disabled fault simulation"}
    sha = hashlib.sha256(data).hexdigest()
    ext = next(e for m, mm, e in MAGIC if mm == mime)
    rel = Path("blobs") / ws["firm_id"] / ws["id"] / f"{sha}{ext}"
    doc_id, job_id, t = db.new_id("doc"), db.new_id("job"), db.now()
    # One write transaction: the duplicate check, the limits and the insert cannot interleave with another upload.
    with db.tx(conn):
        existing = db.row(conn, "SELECT id, status FROM documents WHERE workspace_id=? AND sha256=?", ws["id"], sha)
        if existing:
            return _dup(existing, filename)
        if mime == "application/pdf":
            n = db.row(conn, "SELECT COUNT(*) AS n FROM documents WHERE workspace_id=? AND mime='application/pdf'", ws["id"])["n"]
            if n >= config.MAX_PDFS_PER_WORKSPACE:
                return {"filename": filename, "status": "rejected", "code": "workspace_pdf_limit",
                        "reason": f"This workspace already holds {n} PDFs (limit {config.MAX_PDFS_PER_WORKSPACE})"}
        waiting = "state IN ('queued','retry_wait','running')"
        if db.row(conn, f"SELECT COUNT(*) AS n FROM jobs WHERE firm_id=? AND {waiting}", ws["firm_id"])["n"] >= config.MAX_QUEUED_JOBS_PER_FIRM:
            return {"filename": filename, "status": "rejected", "code": "firm_queue_full",
                    "reason": "Your firm has too many files waiting; try again when the current batch finishes"}
        if db.row(conn, f"SELECT COUNT(*) AS n FROM jobs WHERE {waiting}")["n"] >= config.MAX_QUEUED_JOBS_TOTAL:
            return {"filename": filename, "status": "rejected", "code": "system_busy",
                    "reason": "The processing queue is full; try again in a few minutes"}
        path = config.DATA_DIR / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)  # atomic: a crash never leaves a half-written blob under the final name
        conn.execute("""INSERT INTO documents (id, firm_id, workspace_id, filename, mime, size_bytes, sha256, storage_path,
                        status, stage, uploaded_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (doc_id, ws["firm_id"], ws["id"], filename, mime, len(data), sha, str(rel), "queued", "extract", user_id, t, t))
        conn.execute("""INSERT INTO jobs (id, document_id, firm_id, workspace_id, state, stage, attempts, max_attempts,
                        next_run_at, fault, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (job_id, doc_id, ws["firm_id"], ws["id"], "queued", "extract", 0, config.MAX_ATTEMPTS, t, fault, t, t))
        conn.execute("INSERT INTO job_events (job_id, document_id, at, event, detail) VALUES (?,?,?,?,?)",
                     (job_id, doc_id, t, "queued", f"{filename} ({len(data):,} bytes, sha256 {sha[:12]})" + (f"; simulated fault: {fault}" if fault else "")))
    return {"filename": filename, "status": "accepted", "document_id": doc_id, "job_id": job_id, "sha256": sha, "document_status": "queued"}


def _dup(existing, filename):
    return {"filename": filename, "status": "duplicate", "document_id": existing["id"], "document_status": existing["status"],
            "reason": "These exact bytes are already in this workspace; no new record was created"}
