# Data model

SQLite in WAL mode (`data/practice_desk.sqlite3`); the schema is in `app/db.py`. Every content table carries both `firm_id` and `workspace_id`
(denormalised on purpose), so every read can filter on both without a join.

```mermaid
erDiagram
  FIRMS ||--o{ MEMBERSHIPS : has
  USERS ||--o{ MEMBERSHIPS : "belongs via"
  FIRMS ||--o{ WORKSPACES : owns
  WORKSPACES ||--o{ ASSIGNMENTS : "visible to"
  USERS ||--o{ ASSIGNMENTS : "assigned"
  FIRMS ||--o{ INVITES : issues
  USERS ||--o{ SESSIONS : "signed in"
  WORKSPACES ||--o{ DOCUMENTS : contains
  DOCUMENTS ||--|| JOBS : "processed by"
  DOCUMENTS ||--o{ JOB_EVENTS : timeline
  DOCUMENTS ||--o{ CHUNKS : "indexed as"
  CHUNKS ||--|| CHUNKS_FTS : "rowid = id"
  DOCUMENTS ||--o| FACTS : "structured facts"
  WORKSPACES ||--o{ CHAT_MESSAGES : "per user"
  WORKSPACES ||--o{ QUERY_CACHE : "reuse"

  FIRMS { text id PK; text name }
  USERS { text id PK; text email UK; text password_hash "scrypt" }
  MEMBERSHIPS { text firm_id PK; text user_id PK; text role "owner|admin|accountant|client" }
  WORKSPACES { text id PK; text firm_id FK; text name; int index_version }
  ASSIGNMENTS { text workspace_id PK; text user_id PK }
  INVITES { text token_hash PK; text firm_id; text email; text role; text workspace_id; real expires_at; real accepted_at }
  SESSIONS { text token_hash PK; text user_id; real expires_at }
  DOCUMENTS { text id PK; text firm_id; text workspace_id; text sha256 "UNIQUE(workspace_id, sha256)"; text status; text stage; text failed_stage; text error_code; int pages_done }
  JOBS { text id PK; text document_id UK; text firm_id; text state; text stage; int attempts; int max_attempts; real next_run_at; text lease_owner; real lease_expires_at; text fault }
  JOB_EVENTS { int id PK; text document_id; text event; text detail }
  CHUNKS { int id PK; text document_id; text workspace_id; text firm_id; int page; text kind; text heading; text body; text sentences_json; text bbox_json }
  CHUNKS_FTS { text heading; text body; text boiler }
  FACTS { text document_id PK; text workspace_id; text firm_id; text data_json }
  CHAT_MESSAGES { int id PK; text workspace_id; text firm_id; text user_id; text question; text answer_json }
  QUERY_CACHE { text key PK; text firm_id; text workspace_id; int index_version; real created_at; real last_hit_at; int hits; text response_json }
```

| Table | Notes |
|---|---|
| `users` | Email is unique and case-insensitive. `password_hash` is `scrypt$salt$hash` (scrypt n=2^14, r=8, p=1, 16-byte salt). |
| `memberships` | One role per (firm, user). Owners and admins see every workspace in the firm; accountants and clients see only assigned ones. |
| `workspaces.index_version` | Incremented **in the same transaction** that makes a document Ready. It is part of the cache key. |
| `invites` / `sessions` | Only the SHA-256 of a token is stored; the raw token exists only in the link or cookie. Expired sessions are deleted at each new sign-in. |
| `documents` | `UNIQUE(workspace_id, sha256)` is the dedup rule (see [jobs.md](jobs.md)). `summary_json` holds the list-view summary (routes, flag count, reconciliation status). |
| `jobs` | One job per document (`document_id UNIQUE`), so a retry reuses the same row and the job id is stable. |
| `chunks` / `chunks_fts` | FTS5 with the porter + unicode61 tokenizer. Columns: `heading`, `body`, and `boiler` (boilerplate sentences, down-weighted). Rows are written before publish; visibility comes from `documents.status='ready'`. |
| `facts` | Per-document structured facts for the answer layer: parties by role with GSTIN and evidence, the invoice summary, and line items with page and box. |
| `query_log` | Latency and cache-hit flag per query, used by the metrics. No question text is stored. Trimmed to the last ~10,000 rows. |

**On disk (`PD_DATA_DIR`):**

| Path | Contents | Written |
|---|---|---|
| `practice_desk.sqlite3` (+ `-wal`, `-shm`) | Everything above | Transactions |
| `blobs/{firm}/{workspace}/{sha256}.{ext}` | Original upload bytes | Temp file, then `os.replace` (atomic) |
| `extractions/{document_id}.json` | Extraction output (the contract in [api.md](api.md)) | Temp file, then `os.replace` (atomic) |
| `renders/{document_id}/{page}.png` | Page images for the viewer (a cache) | Regenerated on demand |

**What survives a restart:** everything in the data directory. Jobs left `running` by a dead process are re-queued by lease expiry
(see [jobs.md](jobs.md)). Sessions persist until they expire (7 days).
