"""Background processing: a separate process (python -m app.worker) that polls the jobs table.

Job life cycle (documents.status shown to users in brackets):
  queued [Queued] -> running [Processing: extract] -> running [Processing: index] -> succeeded [Ready]
                          \\-> retry_wait [Processing, retry n/N] -> running ...       \\-> failed [Failed: extraction | indexing]

  * Claiming is fair: at most PD_FIRM_MAX_CONCURRENCY running jobs per firm, and the firm served least
    recently goes first, so one firm's 50-file batch cannot starve another firm's single upload.
  * Leases: a claimed job holds a lease, renewed by a heartbeat while the job runs (so one slow page is not
    mistaken for a dead worker) and after every page. If the worker dies, the lease expires and
    recover_expired() puts the job back (the attempt counts toward the cap). Nothing is lost on restart:
    blobs, extraction JSON, job rows and events are all on disk.
  * Stages are checkpointed: extraction output is saved before indexing, so a retry after an indexing
    failure reuses it instead of OCR-ing again.
  * Retries: transient errors back off 2s, 4s (2^attempt, capped at 60s) up to PD_MAX_ATTEMPTS attempts, then Failed.
    Permanent errors (corrupt or unsupported file) fail immediately. No infinite loops.
"""
import json
import logging
import os
import signal
import socket
import threading
import time

from app import config, db
from app.errors import PermanentError, TransientError
from app.extract.ocr import OCRUnavailable
from app.search.chunker import build_chunks, build_facts
from app.search.index import write_index

log = logging.getLogger("practice_desk.worker")
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


class LeaseLost(Exception):
    pass


def event(conn, job_id, doc_id, name, detail=None):
    conn.execute("INSERT INTO job_events (job_id, document_id, at, event, detail) VALUES (?,?,?,?,?)",
                 (job_id, doc_id, db.now(), name, detail))


def recover_expired(conn):
    t = db.now()
    with db.tx(conn):
        for j in db.rows(conn, "SELECT * FROM jobs WHERE state='running' AND lease_expires_at < ?", t):
            msg = f"worker {j['lease_owner']} stopped responding (lease expired) during {j['stage']}"
            if j["attempts"] >= j["max_attempts"]:
                _fail_tx(conn, j, "worker_lost", msg + "; attempt limit reached")
            else:
                conn.execute("""UPDATE jobs SET state='retry_wait', next_run_at=?, lease_owner=NULL, lease_expires_at=NULL,
                                last_error=?, updated_at=? WHERE id=?""", (t, msg, t, j["id"]))
                event(conn, j["id"], j["document_id"], "lease_expired", msg + "; re-queued")


def claim(conn, worker_id=WORKER_ID):
    t = db.now()
    with db.tx(conn):
        j = db.row(conn, """
            SELECT j.* FROM jobs j
            WHERE j.state IN ('queued','retry_wait') AND j.next_run_at <= ?
              AND (SELECT COUNT(*) FROM jobs r WHERE r.firm_id = j.firm_id AND r.state = 'running') < ?
            ORDER BY (SELECT COUNT(*) FROM jobs r WHERE r.firm_id = j.firm_id AND r.state = 'running'),
                     (SELECT COALESCE(MAX(started_at), 0) FROM jobs r WHERE r.firm_id = j.firm_id),
                     j.next_run_at
            LIMIT 1""", t, config.FIRM_MAX_CONCURRENCY)
        if not j:
            return None
        j["attempts"] += 1
        conn.execute("""UPDATE jobs SET state='running', attempts=?, lease_owner=?, lease_expires_at=?, started_at=?, updated_at=?
                        WHERE id=?""", (j["attempts"], worker_id, t + config.LEASE_SECONDS, t, t, j["id"]))
        conn.execute("UPDATE documents SET status='processing', stage=?, updated_at=? WHERE id=?", (j["stage"], t, j["document_id"]))
        event(conn, j["id"], j["document_id"], "started", f"attempt {j['attempts']}/{j['max_attempts']}, stage {j['stage']}, worker {worker_id}")
    j["lease_owner"] = worker_id
    return j


def _renew(conn, j, done=None, total=None):
    t = db.now()
    with db.tx(conn):
        n = conn.execute("UPDATE jobs SET lease_expires_at=?, updated_at=? WHERE id=? AND lease_owner=? AND state='running'",
                         (t + config.LEASE_SECONDS, t, j["id"], j["lease_owner"])).rowcount
        if done is not None:
            conn.execute("UPDATE documents SET pages_done=?, pages_total=?, updated_at=? WHERE id=?", (done, total, t, j["document_id"]))
    if not n:
        raise LeaseLost(f"lease on {j['id']} was taken over")


class _Heartbeat(threading.Thread):
    """Renews the job lease every LEASE_SECONDS/3 while the job runs. Stops when the job ends, when the lease was
    taken over, or after the processing budget (so a hung job still loses its lease and is recovered)."""

    def __init__(self, j):
        super().__init__(daemon=True, name=f"lease-{j['id']}")
        self.j, self.done = j, threading.Event()

    def run(self):
        conn, started = db.connect(), time.time()
        try:
            while not self.done.wait(config.LEASE_SECONDS / 3) and time.time() - started < config.OCR_DOC_BUDGET_SECONDS * 1.5:
                t = db.now()
                with db.tx(conn):
                    n = conn.execute("UPDATE jobs SET lease_expires_at=? WHERE id=? AND lease_owner=? AND state='running'",
                                     (t + config.LEASE_SECONDS, self.j["id"], self.j["lease_owner"])).rowcount
                if not n:
                    return
        finally:
            db.reset_connection()


def _load_reusable(doc):
    p = config.extraction_path(doc["id"])
    if p.exists():
        try:
            ex = json.loads(p.read_text())
            if ex.get("sha256") == doc["sha256"] and ex.get("pipeline_version") == config.PIPELINE_VERSION:
                return ex
        except (OSError, ValueError):
            pass
    return None


def _load_prebuilt(doc):
    if not config.PREBUILT_DIR:
        return None
    try:
        ex = json.loads((config.PREBUILT_DIR / f"{doc['sha256']}.json").read_text())
    except (OSError, ValueError):
        return None
    return ex if ex.get("pipeline_version") == config.PIPELINE_VERSION else None


def _stage_extract(conn, j, doc):
    from app.extract.pipeline import extract
    ex = _load_reusable(doc)
    if ex:
        event(conn, j["id"], doc["id"], "extraction_reused", "valid extraction output from an earlier attempt found on disk")
    else:
        if j["fault"] == "extract_transient_once" and j["attempts"] == 1:
            raise TransientError("simulated_transient", "Simulated transient OCR outage (demo fault, first attempt only)")
        prebuilt = _load_prebuilt(doc)
        ex = prebuilt or extract((config.DATA_DIR / doc["storage_path"]).read_bytes(), doc["mime"],
                                 progress=lambda d, t: _renew(conn, j, d, t))
        ex.update({"document_id": doc["id"], "sha256": doc["sha256"], "filename": doc["filename"]})
        p = config.extraction_path(doc["id"])
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}-{threading.get_ident()}.tmp")  # private temp: two workers never share one
        tmp.write_text(json.dumps(ex))
        os.replace(tmp, p)
        routes = sorted({pg["route"] for pg in ex["pages"]})
        event(conn, j["id"], doc["id"], "extracted",
              f"{ex['page_count']} page(s) via {', '.join(routes)} in {ex['timing_seconds']}s; type {ex['doc_type']}; "
              f"{len(ex['review_flags'])} review flag(s)"
              + ("; bundled demo file: this output was made at image build by the same pipeline version" if prebuilt else ""))
    t = db.now()
    with db.tx(conn):
        conn.execute("UPDATE jobs SET stage='index', updated_at=? WHERE id=?", (t, j["id"]))
        conn.execute("""UPDATE documents SET stage='index', page_count=?, doc_type=?, title=?, updated_at=?
                        WHERE id=?""", (ex["page_count"], ex["doc_type"], ex.get("title"), t, doc["id"]))
    j["stage"] = "index"
    return ex


def _stage_index(conn, j, doc, ex):
    chunks = build_chunks(ex)
    facts = build_facts(doc, ex)
    n = write_index(conn, doc, chunks, facts)
    event(conn, j["id"], doc["id"], "index_written", f"{n} chunks written (not yet searchable)")
    if j["fault"] == "index_transient_always" or (j["fault"] == "index_transient_once" and j["attempts"] == 1):
        raise TransientError("simulated_transient", "Simulated transient indexing failure after chunks were written (demo fault)")
    summary = {"doc_type": ex["doc_type"], "doc_type_label": ex.get("doc_type_label"), "title": ex.get("title"),
               "chunks": n, "review_flags": len(ex.get("review_flags", [])), "warnings": len(ex.get("warnings", [])),
               "routes": sorted({p["route"] for p in ex["pages"]}),
               "reconciliation": (ex.get("invoice") or {}).get("reconciliation", {}).get("status")}
    t = db.now()
    with db.tx(conn):
        ok = conn.execute("""UPDATE jobs SET state='succeeded', finished_at=?, updated_at=?, lease_owner=NULL, lease_expires_at=NULL,
                             last_error=NULL WHERE id=? AND lease_owner=? AND state='running'""",
                          (t, t, j["id"], j["lease_owner"])).rowcount
        if not ok:
            raise LeaseLost("lease lost before publish")
        conn.execute("""UPDATE documents SET status='ready', stage='done', failed_stage=NULL, error_code=NULL, error_message=NULL,
                        ready_at=?, updated_at=?, summary_json=? WHERE id=?""", (t, t, json.dumps(summary), doc["id"]))
        conn.execute("UPDATE workspaces SET index_version = index_version + 1 WHERE id=?", (doc["workspace_id"],))
        conn.execute("DELETE FROM query_cache WHERE workspace_id=?", (doc["workspace_id"],))
        event(conn, j["id"], doc["id"], "ready", f"published: searchable in workspace (index version bumped, {n} chunks)")


def _fail_tx(conn, j, code, msg):
    t = db.now()
    failed_stage = "extraction" if j["stage"] == "extract" else "indexing"
    conn.execute("""UPDATE jobs SET state='failed', finished_at=?, updated_at=?, last_error=?, lease_owner=NULL, lease_expires_at=NULL
                    WHERE id=?""", (t, t, msg, j["id"]))
    conn.execute("""UPDATE documents SET status='failed', failed_stage=?, error_code=?, error_message=?, updated_at=? WHERE id=?""",
                 (failed_stage, code, msg, t, j["document_id"]))
    event(conn, j["id"], j["document_id"], "failed", f"{failed_stage} failed [{code}]: {msg}")


def _retry_or_fail(conn, j, code, msg):
    t = db.now()
    with db.tx(conn):
        if j["attempts"] >= j["max_attempts"]:
            _fail_tx(conn, j, code, f"{msg} (gave up after {j['attempts']} attempts)")
            return
        delay = min(60, 2 ** j["attempts"])
        conn.execute("""UPDATE jobs SET state='retry_wait', next_run_at=?, last_error=?, lease_owner=NULL, lease_expires_at=NULL, updated_at=?
                        WHERE id=?""", (t + delay, msg, t, j["id"]))
        conn.execute("UPDATE documents SET error_message=?, updated_at=? WHERE id=?", (f"retrying: {msg}", t, j["document_id"]))
        event(conn, j["id"], j["document_id"], "retry_scheduled", f"[{code}] {msg}; retry {j['attempts'] + 1}/{j['max_attempts']} in {delay}s")


def run_job(conn, j):
    doc = db.row(conn, "SELECT * FROM documents WHERE id=?", j["document_id"])
    beat = _Heartbeat(j)
    beat.start()
    try:
        ex = None
        if j["stage"] == "extract":
            ex = _stage_extract(conn, j, doc)
        if ex is None:
            ex = _load_reusable(doc)
            if ex is not None:
                event(conn, j["id"], doc["id"], "extraction_reused", "resuming at indexing with the saved extraction output")
            else:  # extraction artefact missing (e.g. pipeline upgraded): redo extraction first
                with db.tx(conn):
                    conn.execute("UPDATE jobs SET stage='extract' WHERE id=?", (j["id"],))
                j["stage"] = "extract"
                ex = _stage_extract(conn, j, doc)
        _stage_index(conn, j, doc, ex)
    except LeaseLost as e:
        log.warning("%s", e)
    except PermanentError as e:
        with db.tx(conn):
            _fail_tx(conn, j, e.code, str(e))
    except (TransientError, OCRUnavailable) as e:
        _retry_or_fail(conn, j, getattr(e, "code", "ocr_unavailable"), str(e))
    except Exception as e:  # unknown: treat as transient, bounded by the attempt cap
        log.exception("job %s failed", j["id"])
        _retry_or_fail(conn, j, "internal_error", f"{type(e).__name__}: {e}")
    finally:
        beat.done.set()
        beat.join()


def process_next(conn=None, worker_id=WORKER_ID):
    """Claim and run one job. Returns True if a job was processed. Used by tests and the eval harness."""
    conn = conn or db.connect()
    j = claim(conn, worker_id)
    if not j:
        return False
    run_job(conn, j)
    return True


def drain(timeout=600):
    """Process until no runnable job is left (waits for scheduled retries). Test/eval helper."""
    conn = db.connect()
    end = time.time() + timeout
    while time.time() < end:
        recover_expired(conn)
        if process_next(conn):
            continue
        pending = db.row(conn, "SELECT MIN(next_run_at) AS t, COUNT(*) AS n FROM jobs WHERE state IN ('queued','retry_wait')")
        if not pending["n"]:
            return
        time.sleep(max(0.05, min(1.0, (pending["t"] or 0) - time.time())))
    raise TimeoutError("jobs did not drain in time")


class Worker:
    def __init__(self, threads=config.WORKER_THREADS):
        self.threads = threads
        self.stop = threading.Event()

    def _loop(self, n):
        conn = db.connect()
        wid = f"{WORKER_ID}/t{n}"
        last_recover = 0
        while not self.stop.is_set():
            try:
                if time.time() - last_recover > 5:
                    recover_expired(conn)
                    last_recover = time.time()
                if not process_next(conn, wid):
                    self.stop.wait(config.POLL_SECONDS)
            except Exception:
                log.exception("worker loop error")
                self.stop.wait(2)

    def start(self):
        ts = [threading.Thread(target=self._loop, args=(i,), daemon=True, name=f"worker-{i}") for i in range(self.threads)]
        for t in ts:
            t.start()
        return ts


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init()
    w = Worker()
    signal.signal(signal.SIGTERM, lambda *_: w.stop.set())
    ts = w.start()
    log.info("worker %s started with %d threads (data dir %s)", WORKER_ID, w.threads, config.DATA_DIR)
    try:
        while any(t.is_alive() for t in ts):
            time.sleep(1)
    except KeyboardInterrupt:
        w.stop.set()


if __name__ == "__main__":
    main()
