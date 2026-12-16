# Practice Desk: High-Level Design

Practice Desk lets an accounting firm upload a client's documents (PDF, PNG, JPEG), turns them into cited, structured
data in the background, and answers questions only from that client's processed documents. Every answer points back to a
page and a region of the source.

This folder covers the system shape, tenant boundaries, assumptions, capacity, signals, shared-resource limits,
degradation and cost. The low-level contracts are in [`../LLD`](../LLD/README.md).

## 1. System diagram and tenant boundaries

```mermaid
flowchart LR
  subgraph Browser["Browser (one session = one user)"]
    UI["SPA: firm + client switcher,<br/>documents, viewer, ask"]
  end

  subgraph API["API process (FastAPI, stateless)"]
    AUTH["Session + CSRF check"]
    ACL["require_workspace()<br/>firm + assignment check<br/>(404 on any miss)"]
    UP["Upload acceptance<br/>sniff · limits · sha256 dedup"]
    ASK["Answer service<br/>structured facts + clause search<br/>+ reuse cache"]
    VIEW["Document / page / export"]
  end

  subgraph Worker["Worker process (separate, restartable)"]
    CLAIM["Fair claim<br/>(per-firm cap, lease)"]
    EXT["Extract<br/>text layer → OCR fallback per page<br/>layout · tables · fields · flags"]
    IDX["Index<br/>chunks + FTS + facts<br/>→ atomic publish"]
  end

  subgraph Store["Data directory (one volume)"]
    DB[("SQLite WAL<br/>tenancy · documents · jobs<br/>chunks/FTS · facts · cache · chat")]
    BLOB[["blobs/{firm}/{workspace}/{sha256}.ext"]]
    EXJ[["extractions/{doc}.json"]]
  end

  UI -- "cookie + X-Requested-With" --> AUTH --> ACL
  ACL --> UP & ASK & VIEW
  UP -- "insert document + job (one tx)" --> DB
  UP --> BLOB
  CLAIM -- "lease" --> DB
  CLAIM --> EXT --> IDX
  EXT --> BLOB
  EXT --> EXJ
  IDX -- "status=ready, index_version+1,<br/>drop workspace cache (one tx)" --> DB
  ASK -- "WHERE firm_id AND workspace_id<br/>AND status='ready'" --> DB
  VIEW --> EXJ & BLOB
```

**Tenant boundary.** The firm is the tenant. A client workspace sits inside exactly one firm. These rules apply
everywhere:

| Layer | Boundary rule |
|---|---|
| Identity | Self-serve sign-up always creates a **new** firm owned by the new user. Joining an existing firm needs an invite token that the firm's owner or admin issued, bound to one email address, and (for client users) one workspace. |
| Authorisation | Every route that touches client data calls `require_workspace(user, ws)`. It passes only for the firm's owner or admin, or for a member assigned to that workspace. Every failure, including "exists but not yours", returns **404**, so ids cannot be probed. |
| Data access | Every query on documents, chunks, facts, chat, cache and search also filters on `workspace_id` **and** `firm_id`. A document id from another workspace resolves to 404 even for a user who can see both workspaces. |
| Storage | Blobs are stored under `blobs/{firm}/{workspace}/`. Dedup is per workspace: the same bytes in two clients are two independent documents. |
| Derived data | The answer cache key starts with `(firm, workspace)`. Chat history is keyed by `(workspace, user)`. Switching client loads that client's own history and sends no earlier context. |
| Processing | Each job carries `firm_id`. The claim query caps concurrent jobs per firm, so a large batch from one firm cannot stall another firm. |

## 2. Request flows (summary)

1. **Upload.** The API sniffs the type from the bytes, enforces the limits, and hashes the file with SHA-256.
   The first upload of those bytes in that workspace writes the blob atomically and inserts `document(queued)` plus `job(queued)` in one transaction.
   The API returns `202` with a stable `document_id` straight away; a repeat of the same bytes returns `duplicate` with the existing id.
2. **Process.** A worker claims the job with a lease, extracts it page by page (a heartbeat renews the lease while it works, and progress is reported after each page),
   and saves the extraction JSON. It then writes chunks, the FTS index and facts. These rows are invisible until **publish**:
   one transaction sets `status=ready`, bumps `workspace.index_version` and drops that workspace's cache entries.
3. **Ask.** The API checks access, then builds the cache key from the current `index_version`. On a miss it answers from
   ready documents only, using structured facts (parties, GSTINs, line items) and clause-level FTS. It returns the answer with citations, ranked evidence and context,
   plus a scope note computed fresh on every request (how many documents are still processing or failed).

The full sequence diagram is in [`LLD/sequence.md`](../LLD/sequence.md).

## 3. Assumptions

- **Documents** are business documents, mostly Indian GST invoices, credit notes, registrations, registers, agreements and notices, in English.
  Amounts use Indian or Western digit grouping. Ambiguous dates are read as DD/MM, and that assumption is recorded on the field.
- **Volume per firm** is modest: tens of client workspaces, up to 50 PDFs per workspace, and documents of 1–60 pages. Upload traffic is bursty
  (month-end and filing deadlines), so queueing is acceptable as long as status stays honest and queries stay fast.
- **Answers must be verifiable**, not eloquent. A wrong-but-fluent answer is worse than "Not found". The answer layer is extractive:
  it never writes a value that is not in the source, and it labels the role of every party it names.
- **Privacy:** client documents are confidential. Nothing is sent to a third-party API. OCR runs locally on CPU (RapidOCR, PP-OCR ONNX models
  baked into the image).
- **A single node is enough for the demo**: SQLite in WAL mode on one volume, with the API and worker as two processes. §8 gives the
  scale-out path, which keeps the same job states, keys and contracts.
- Demo users are seeded, which the brief allows. Passwords are hashed with scrypt, and the demo password comes from the environment.

## 4. Pipeline choice (why this extraction design)

| Option | Verdict |
|---|---|
| **Text layer first, per page** (PyMuPDF word boxes) | Used. Exact text and exact coordinates, about 5–45 ms per page. It also fixes PDFs where `pdftotext -layout` scrambles the column order, because cells are placed by geometry. |
| **Local OCR fallback per page** (RapidOCR / PP-OCRv6, CPU) | Used for pages with no usable text layer, and for images embedded in otherwise digital pages (the "mixed" route). It gives a confidence and a quad per line. It also detects rotation (90/180/270) and returns deskewed boxes. |
| Hosted document AI or LLM vision | Not used. It sends client data off-box, costs per page, and is non-deterministic. The pipeline keeps a seam (`ocr_page()`) where a handwriting model could be called **only for flagged regions**. |
| Tesseract | Not used. It is weaker on photographed and skewed scans and on handwriting, and it needs a system install. |

The same layout engine runs on both routes. It clusters rows, finds tables from their headers, reads in reading order with an XY-cut,
then extracts fields with a citation for each one. Uncertainty is surfaced, never resolved by guessing: below 0.60 confidence the text is withheld (`[illegible]`),
0.60–0.85 is flagged for review, ink with no recognised text is flagged as an *unrecognised mark*, and overlapping regions are flagged. Totals
are reconciled (page subtotal against page rows, subtotal against rows, subtotal + taxes + charges against the printed total), and every
difference is reported with the printed value kept as printed.

## 5. Backlog and query signals

All of these are exposed without document content at `GET /api/ops/metrics` and on the **Operations** page, scoped to the caller's own firms (the operator runs the same queries without the firm filter).

| Signal | Source | Alert / action |
|---|---|---|
| Waiting jobs (`queued` + `retry_wait`) | `jobs` by state | > 200 for 10 min → add worker replicas |
| Oldest waiting job age | `min(created_at)` of waiting jobs | > 5 min → scale out; > 30 min → page on-call |
| Firms with running jobs vs per-firm cap | `jobs` running by firm | One firm pinned at its cap while others wait points to a large batch; fairness is working |
| Upload → ready p50/p95 | `finished_at - created_at` | p95 > 10 min for under-10-page documents → check OCR latency |
| Failures by stage and code | `documents.failed_stage`, `error_code` | A spike in `extraction/ocr_unavailable` or `internal_error` → OCR runtime fault; `unreadable_pdf` alone is user error |
| Retries and lease expiries | `job_events` (`retry_scheduled`, `lease_expired`) | Lease expiries mean workers are dying (OOM?) |
| Query p50/p95 | `query_log.ms` | p95 > 500 ms → index too large for one node, or writer contention |
| Cache hit ratio | `query_log.cache_hit` | Low ratio is fine; a sudden drop to 0 after deploy means a version bump |

## 6. Capacity plan

Measured on the evaluation machine (8 logical CPUs, 1 worker thread, 2 ONNX threads per job). See `EVALUATION.md`.

| Work | Measured | Per worker (≈2 vCPU) |
|---|---|---|
| Text-layer page | 5–45 ms (24-page agreement 0.10 s; 7-page register 0.08 s) | ~50,000 pages/h |
| OCR page (scan / photo / handwriting) | 3.8–9 s (2-page timber scan 18.3 s) | ~450–900 pages/h |
| Whole demo seed: 14 docs / 47 pages, 6 OCR pages | 50 s end to end, including indexing | |
| Query (structured / passage / cache hit) | ~1–5 ms / 15–90 ms / <1 ms | hundreds of QPS per API process |
| Worker memory (peak RSS, measured in the Linux image) | text-layer document ≈ 90 MB; one OCR page 400–950 MB (the 2-page timber scan is the worst) | API process ≈ 65 MB |

**Sizing a busy filing week.** Take 30 firms, each uploading a full 50-PDF workspace of about 4 pages per document, with 30% of pages scanned.
That is 6,000 pages, of which 1,800 are OCR pages. At about 7 s each that is ≈ 3.5 worker-hours of OCR, while the text pages total ≈ 4 minutes.
With 4 workers (8 vCPU) the backlog clears in under an hour, and the per-firm cap keeps each firm's first documents flowing within minutes.
OCR is the only resource that matters for capacity; scale workers on *oldest waiting age*. Give each OCR worker thread about 1 GB of memory.
Shrinking the detector to 1280 px saves only about half of that and adds false review flags (17 instead of 9 on the timber scan), so it was not used.

**Storage.** The blob is the original bytes. The extraction JSON is about 10–50 KB per OCR page and up to ≈ 100 KB per dense text page
(the register is 740 KB for 7 pages because every cell carries a box). The index is about 1–2 KB of text per chunk; the demo corpus is 895 chunks.
50 workspaces × 50 PDFs × 5 pages → about 2–4 GB per firm-year including blobs. That fits on one volume for the demo and belongs in object storage at scale.

## 7. Shared-resource limits (noisy-neighbour protection)

| Limit | Default | Why |
|---|---|---|
| Upload size / pages / image pixels | 25 MB / 60 pages / 40 MP | Bounds the memory and time of one job; rejected at upload with a clear code |
| PDFs per client workspace | 50 | Brief requirement; keeps each workspace index small |
| Files per batch request | 20 | Bounds request memory |
| Waiting jobs per firm | 200 | One firm cannot fill the queue (`firm_queue_full`) |
| Waiting jobs, all firms | 1,000 | Open sign-up cannot flood the workers (`system_busy`) |
| Request body | 20 × 25 MB | Refused with 413 before parsing, so one request cannot fill the disk |
| Concurrent jobs per firm | 1 (`PD_FIRM_MAX_CONCURRENCY`) | Fair claim: least-recently-served firm first |
| Processing time budget per document | 600 s | A pathological file cannot hold a worker forever |
| Attempts per job | 3, backoff 2 s → 4 s | No infinite retry loops |
| Lease | 90 s, renewed every 30 s by a heartbeat and after every page | A dead worker's job is re-queued within about 90 s; a slow but live one is not |
| Answer cache | 2,000 entries, TTL 900 s, LRU | Bounded memory and disk |
| Login / sign-up attempts | 10 failed logins (10 sign-ups) per 5 min per email | Brute-force damping without locking out a shared demo account |

## 8. Degradation: OCR or model slow or unavailable

| Situation | Behaviour |
|---|---|
| OCR slow | A heartbeat renews the lease while the job runs, so slow is not mistaken for dead. Progress (`3/7 pages`) is visible. Past the per-document budget the job fails as `time_budget` (transient: retried, then Failed in extraction). Queries are unaffected because no OCR or model call is on the query path. |
| Host too small for OCR (the free demo host: 512 MB, 0.1 CPU) | `PD_OCR_ENABLED=0`. A page that needs OCR fails at once with `ocr_disabled` (permanent: no retries burn the tiny CPU), and the upload box says so before anyone uploads. Text-layer PDFs are unaffected. The bundled fixtures come from `prebuilt/`: the same pipeline's output, made in the same Linux image and keyed by sha256 + pipeline version (a test fails if it goes stale), so a cold start re-seeds in seconds instead of minutes. |
| OCR engine unavailable (model load error, ONNX crash) | `OCRUnavailable` is treated as transient: retried with backoff up to 3 attempts, then **Failed in extraction** with the reason. Text-layer documents keep processing. Already-indexed documents stay searchable. |
| Worker process dies mid-job | The lease expires, `recover_expired` re-queues the job, and the next worker resumes at the failed stage. Extraction output is reused if its `sha256` and pipeline version match. |
| Indexing fails after a partial write | Chunks are written invisibly. A retry deletes them and rewrites them in one transaction, then publishes. No duplicates and no half-visible index (verified by evaluation check B4). |
| Upload while queries run | Queries read only `status='ready'` rows. The scope note tells the user how many documents are still processing, so an incomplete index is never presented as complete. |
| Database writer busy | WAL mode lets readers run during writes. Writers use `BEGIN IMMEDIATE` with a 30 s busy timeout, and every transaction is short (the OCR itself runs outside them). |

## 9. Cost trade-offs

| Choice | Cost now | Alternative and when to switch |
|---|---|---|
| Local CPU OCR | $0 per page; about 7 s of CPU per scanned page | Hosted document AI costs roughly $1–15 per 1,000 pages and handles handwriting better. Switch per flagged region only, to keep cost proportional to doubt. |
| Extractive answers (no LLM) | $0 per query; deterministic; no hallucinated values | An LLM could phrase answers **over the same cited evidence** (≈ $0.002–0.02 per query). The cache key already includes an answer-model version, so adding one invalidates cleanly. |
| SQLite + FTS5 on one volume | Free-tier friendly, with no separate database to run | Move to Postgres (RLS on `firm_id`, `tsvector` or `pgvector`) and object storage once there are several API nodes or more than ≈ 50 GB. |
| Reuse cache | Saves repeated retrieval per (firm, workspace, question, index version) | A shared Redis cache with the same key once there are several API nodes. |
| Single container (API + worker) on a free host | $0 (Render free: 512 MB, 0.1 CPU, sleeps after 15 min idle, so OCR is off there, see §8); data is lost on host restart unless a volume is attached. Live OCR needs about 1 GB per worker thread, for example Render Standard or Hugging Face PRO with CPU Basic (2 vCPU, 16 GB) | Separate API and worker deployments, with workers on spot or preemptible CPU (leases make preemption safe). |

## 10. Scale-out path (no contract changes)

- **Queue:** keep the `jobs` table semantics (states, leases, attempts) on Postgres using `FOR UPDATE SKIP LOCKED`, or move to SQS/Redis streams with the same
  idempotency key (`document_id`) and publish-step rule.
- **Index:** a per-workspace index version is already the unit of invalidation. Shard by firm when needed.
- **Security:** Postgres row-level security on `firm_id` as defence in depth, per-firm encryption keys for blobs, and audit logs of access to
  documents.
