# Upload to search: sequence

```mermaid
sequenceDiagram
  autonumber
  actor U as Accountant (browser)
  participant API as API (FastAPI)
  participant DB as SQLite (WAL)
  participant FS as Data dir (blobs, extractions)
  participant W as Worker
  participant OCR as RapidOCR (local)

  U->>API: POST /workspaces/{ws}/documents (files[], X-Requested-With)
  API->>DB: require_workspace(user, ws) (firm + assignment)
  API->>API: sniff magic bytes · size/type limits · sha256
  API->>DB: SELECT documents WHERE workspace_id, sha256
  alt same bytes already in this workspace
    API-->>U: 202 {status: duplicate, document_id (existing)}
  else new content
    API->>FS: write blobs/{firm}/{ws}/{sha}.pdf (tmp + os.replace)
    API->>DB: BEGIN; INSERT document(queued) + job(queued) + event; COMMIT
    API-->>U: 202 {status: accepted, document_id, job_id}
  end
  U->>API: GET /documents (poll every 1.5 s while busy)

  loop every 0.5 s per worker thread
    W->>DB: recover_expired() · claim(): fair per firm, lease 90 s, attempts+1
  end
  W->>DB: document → processing(stage=extract)
  W->>FS: extraction JSON exists with same sha256 + pipeline version?
  alt reusable
    W->>DB: event extraction_reused
  else extract
    loop each page
      alt usable text layer
        W->>W: PyMuPDF word boxes
      else scanned / image
        W->>OCR: page image (rotation detect, deskew)
        OCR-->>W: lines + quads + confidence
      end
      W->>W: layout (rows, tables, reading order) · flags
      W->>DB: renew lease (also every 30 s by heartbeat) · pages_done++
    end
    W->>W: fields · parties · line items · totals · reconciliation
    W->>FS: write extractions/{doc}.json (tmp + os.replace)
    W->>DB: job.stage = index · event extracted
  end
  W->>DB: BEGIN; DELETE old chunks/FTS/facts of doc; INSERT new; COMMIT (invisible: doc not ready)
  W->>DB: BEGIN; check lease owner; doc → ready; job → succeeded; ws.index_version += 1; DELETE ws cache; COMMIT
  Note over DB: Readers see the old index until this commit,<br/>then the complete new one: never a partial index.

  U->>API: POST /workspaces/{ws}/ask {question}
  API->>DB: require_workspace · read ws.index_version
  API->>DB: query_cache[key(firm, ws, q, scope, index_version, versions)]?
  alt hit (fresh, same index version)
    DB-->>API: stored answer
  else miss
    API->>DB: facts + FTS (firm_id, workspace_id, status='ready')
    API->>API: compose parts · citations · conflicts · evidence + context
    API->>DB: store cache entry
  end
  API->>DB: scope (ready / processing / failed counts): always fresh
  API-->>U: answer + citations (doc, page, bbox) + cache {hit, key} + scope note
  U->>API: click citation → GET /documents/{doc}/pages/{n}.png (same access check) → highlight bbox
```

## Query during processing (brief demo 3)

```mermaid
sequenceDiagram
  participant U as User
  participant API
  participant DB
  participant W as Worker
  U->>API: upload receiving_log.pdf
  API-->>U: 202 accepted (doc B queued)
  W->>DB: claim B → processing (OCR page 2…)
  U->>API: ask "How many pallets of thermal sleeves were accepted?"
  API->>DB: search ready docs only (A1…A4)
  API-->>U: Not found in the indexed documents.<br/>scope: "Searched 4 ready document(s). 1 still processing are not included yet"
  W->>DB: publish B (index_version 4→5, cache for ws dropped)
  U->>API: ask again
  API-->>U: "Qty: 47; Decision: accepted" (receiving packet p.2), fresh computation (key changed)
```

This exact sequence runs as evaluation check **B2**, with a real background worker thread.
