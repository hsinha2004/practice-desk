"""SQLite persistence (WAL mode). One connection per thread; the API and the worker processes share
the database file. Production replaces this with Postgres (see HLD/), the schema maps 1:1."""
import sqlite3
import threading
import time
import uuid

from app import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL,
  password_hash TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS firms (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS memberships (
  firm_id TEXT NOT NULL REFERENCES firms(id), user_id TEXT NOT NULL REFERENCES users(id),
  role TEXT NOT NULL CHECK (role IN ('owner','admin','accountant','client')), created_at REAL NOT NULL,
  PRIMARY KEY (firm_id, user_id));
CREATE TABLE IF NOT EXISTS workspaces (
  id TEXT PRIMARY KEY, firm_id TEXT NOT NULL REFERENCES firms(id), name TEXT NOT NULL,
  index_version INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS assignments (
  workspace_id TEXT NOT NULL REFERENCES workspaces(id), user_id TEXT NOT NULL REFERENCES users(id),
  created_at REAL NOT NULL, PRIMARY KEY (workspace_id, user_id));
CREATE TABLE IF NOT EXISTS invites (
  token_hash TEXT PRIMARY KEY, firm_id TEXT NOT NULL, email TEXT NOT NULL COLLATE NOCASE, role TEXT NOT NULL,
  workspace_id TEXT, created_by TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, accepted_at REAL);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY, firm_id TEXT NOT NULL, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  filename TEXT NOT NULL, mime TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
  storage_path TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('queued','processing','ready','failed')),
  stage TEXT, failed_stage TEXT, error_code TEXT, error_message TEXT,
  pages_total INTEGER, pages_done INTEGER DEFAULT 0, page_count INTEGER,
  doc_type TEXT, title TEXT, summary_json TEXT,
  uploaded_by TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, ready_at REAL,
  UNIQUE (workspace_id, sha256));
CREATE INDEX IF NOT EXISTS ix_documents_ws ON documents(workspace_id, status);

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, document_id TEXT NOT NULL UNIQUE REFERENCES documents(id),
  firm_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued','running','retry_wait','succeeded','failed')),
  stage TEXT NOT NULL DEFAULT 'extract', attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
  next_run_at REAL NOT NULL, lease_owner TEXT, lease_expires_at REAL, last_error TEXT, fault TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, started_at REAL, finished_at REAL);
CREATE INDEX IF NOT EXISTS ix_jobs_claim ON jobs(state, next_run_at);
CREATE INDEX IF NOT EXISTS ix_jobs_firm_state ON jobs(firm_id, state);  -- per-firm running counts in claim()
CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, document_id TEXT NOT NULL,
  at REAL NOT NULL, event TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_job_events_doc ON job_events(document_id);

CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, document_id TEXT NOT NULL, workspace_id TEXT NOT NULL, firm_id TEXT NOT NULL,
  page INTEGER NOT NULL, kind TEXT NOT NULL, section TEXT, heading TEXT, body TEXT NOT NULL, boiler TEXT,
  sentences_json TEXT, bbox_json TEXT, ord INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_chunks_doc ON chunks(document_id);
CREATE INDEX IF NOT EXISTS ix_chunks_ws ON chunks(workspace_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(heading, body, boiler, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS facts (
  document_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, firm_id TEXT NOT NULL, data_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_facts_ws ON facts(workspace_id);

CREATE TABLE IF NOT EXISTS chat_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, firm_id TEXT NOT NULL, user_id TEXT NOT NULL,
  question TEXT NOT NULL, document_id TEXT, answer_json TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_chat_ws_user ON chat_messages(workspace_id, user_id);
CREATE TABLE IF NOT EXISTS query_cache (
  key TEXT PRIMARY KEY, firm_id TEXT NOT NULL, workspace_id TEXT NOT NULL, index_version INTEGER NOT NULL,
  created_at REAL NOT NULL, last_hit_at REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 0, response_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_cache_ws ON query_cache(workspace_id);
CREATE TABLE IF NOT EXISTS query_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, at REAL NOT NULL, ms REAL NOT NULL, cache_hit INTEGER NOT NULL);
"""


def connect():
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "path", None) != str(db_path()):
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path(), timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        _local.conn, _local.path = conn, str(db_path())
    return conn


def db_path():
    return config.DATA_DIR / "practice_desk.sqlite3"


def init():
    conn = connect()
    conn.executescript(SCHEMA)
    return conn


class tx:
    """BEGIN IMMEDIATE ... COMMIT/ROLLBACK. Immediate mode takes the write lock up front so concurrent
    claimers (several worker threads/processes) serialise cleanly instead of deadlocking on upgrade."""

    def __init__(self, conn=None):
        self.conn = conn or connect()

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, et, ev, tb):
        self.conn.execute("ROLLBACK" if et else "COMMIT")
        return False


def new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def now():
    return time.time()


def row(conn, sql, *args):
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def rows(conn, sql, *args):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def reset_connection():
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None
