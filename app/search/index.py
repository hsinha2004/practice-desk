"""Index writes. Two steps so a document is never half-visible:

  write_index(): replace this document's chunks/facts (delete-then-insert, one transaction). The rows are
                 committed but invisible, because every search joins on documents.status = 'ready'.
  publish (in app.worker._stage_index): flip the document to ready, bump the workspace index_version and
                 drop the workspace's cached answers, in one transaction that also checks the job lease.

A crash or fault between the two leaves invisible rows that the retry overwrites (delete-then-insert),
so a retry can never duplicate search hits, even when some of the work was already written.
"""
import json

from app import db


def write_index(conn, doc, chunks, facts):
    with db.tx(conn):
        conn.execute("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE document_id=?)", (doc["id"],))
        conn.execute("DELETE FROM chunks WHERE document_id=?", (doc["id"],))
        for c in chunks:
            low = [s.get("boiler") or s.get("xref") for s in c["sentences"]]  # see chunker.XREF_RE
            body = " ".join(s["text"] for s, lo in zip(c["sentences"], low) if not lo)
            boiler = " ".join(s["text"] for s, lo in zip(c["sentences"], low) if lo)
            heading = " ".join(x for x in [c.get("section") if c["kind"] in ("clause",) else None,
                                           None if c.get("heading_boiler") else c.get("heading")] if x)
            if c.get("heading_boiler"):
                boiler = f'{c.get("heading") or ""} {boiler}'.strip()
            cur = conn.execute(
                """INSERT INTO chunks (document_id, workspace_id, firm_id, page, kind, section, heading, body, boiler,
                   sentences_json, bbox_json, ord) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (doc["id"], doc["workspace_id"], doc["firm_id"], c["page"], c["kind"], c.get("section"), c.get("heading"),
                 body, boiler, json.dumps(c["sentences"]), json.dumps(c.get("bbox")), c["ord"]))
            conn.execute("INSERT INTO chunks_fts (rowid, heading, body, boiler) VALUES (?,?,?,?)",
                         (cur.lastrowid, heading, body, boiler))
        conn.execute("INSERT OR REPLACE INTO facts (document_id, workspace_id, firm_id, data_json) VALUES (?,?,?,?)",
                     (doc["id"], doc["workspace_id"], doc["firm_id"], json.dumps(facts)))
    return len(chunks)
