# Jobs: states, retries, leases, dedup, restart

## Document status (what users see) vs job state (what workers use)

| Document `status` | Job `state` | Meaning |
|---|---|---|
| `queued` | `queued` | Accepted with a stable `document_id`; waiting for a worker |
| `processing` (`stage=extract`, `pages_done/pages_total`) | `running` | Extracting; the lease is renewed by a heartbeat every 30 s and after every page |
| `processing` (`stage=index`) | `running` | Writing chunks, FTS rows and facts (not visible yet) |
| `processing` + "retry n/3 scheduled" | `retry_wait` | A transient error happened; waiting out the backoff |
| `ready` | `succeeded` | Published: searchable, `index_version` bumped |
| `failed` (`failed_stage=extraction\|indexing`, `error_code`, `error_message`) | `failed` | Permanent error, or attempts exhausted |

```mermaid
stateDiagram-v2
  [*] --> queued: upload accepted (document + job in one tx)
  queued --> running: claim (lease 90s, attempts+1)
  retry_wait --> running: claim when next_run_at <= now
  running --> running: heartbeat / page done → renew lease, progress
  running --> succeeded: publish tx (lease still ours)
  running --> retry_wait: TransientError / OCRUnavailable / unknown error, attempts < max
  running --> failed: PermanentError (e.g. unreadable_pdf)
  running --> failed: attempts == max
  running --> retry_wait: lease expired (worker died), attempts < max
  running --> failed: lease expired, attempts == max (worker_lost)
  failed --> queued: manual Retry (attempts reset, resumes at failed stage)
  succeeded --> [*]
```

## Stages and checkpoints

1. **extract.** If `extractions/{doc}.json` exists and its `sha256` and `pipeline_version` match, it is **reused** (event `extraction_reused`).
   Otherwise the pipeline runs and the JSON is written atomically (temp file, then `os.replace`). The job row then moves to `stage=index`, so
   a later retry resumes at indexing.
2. **index.** One transaction deletes any earlier chunks, FTS rows and facts for the document and inserts the new set (event `index_written`).
   These rows are invisible because search requires `documents.status='ready'`.
3. **publish.** One transaction re-checks `lease_owner = me`, sets the document `ready`, the job `succeeded`, `workspace.index_version += 1`,
   and deletes that workspace's `query_cache` rows. A worker that lost its lease cannot publish (tested).

## Retry rules

| Error class | Examples | Action |
|---|---|---|
| `PermanentError` | `unreadable_pdf`, `encrypted_pdf`, `too_many_pages`, `image_too_large`, `unreadable_page` | Failed immediately (attempts = 1); retrying cannot help |
| `TransientError`, `OCRUnavailable` | OCR engine load or inference failure, `time_budget`, simulated outage | Retry after `2^attempts` s (2 s, 4 s; capped at 60 s), at most `PD_MAX_ATTEMPTS = 3` attempts |
| Unknown exception | bugs, I/O | Treated as transient, under the same cap; the stack trace is logged and `internal_error` recorded |
| Slow page (one OCR page longer than the lease) | Large photo, busy CPU | Not a failure: a heartbeat thread renews the lease every `LEASE/3` while the job runs (stops after 1.5 × the document budget, so a hung job is still recovered). Tested in `test_slow_page_keeps_its_lease` |
| Lease expired | Worker killed or OOM | `recover_expired` (each worker runs it every 5 s) re-queues the job if attempts remain, otherwise fails it with `worker_lost` |

There is no infinite loop: every path either succeeds, or reaches `failed` after at most 3 claims. Manual **Retry** on a failed document is
explicit, resets attempts, clears any simulated fault, and resumes at the failed stage.

**Idempotency.** Every stage can be re-run. Extraction output is a pure function of (bytes, pipeline version). Indexing replaces the document's rows inside one
transaction. Publish is guarded by the lease. Evaluation check B4 runs an index retry after a partial write: the chunk count equals a clean run and there are no orphan FTS rows.

## Dedup rules

- The identity is `(workspace_id, sha256(bytes))`, enforced by a `UNIQUE` constraint. Same bytes again in the same workspace returns `status: duplicate` with
  the existing `document_id` and status. No new document, job or index rows are created, so searches return no duplicate hits.
- A concurrent upload race is settled by the constraint (`IntegrityError`, then the response points at the winner).
- The filename is **not** identity. The same name with different bytes is a new document; the same bytes under a different name is a duplicate.
- The same bytes in another workspace or firm are independent, because tenants never share records.

## Fairness and isolation

The claim query picks the next runnable job ordered by: (1) how many jobs that firm already has running, with a hard cap of
`PD_FIRM_MAX_CONCURRENCY`; (2) the least-recently-served firm; (3) `next_run_at`. A 50-file batch from one firm therefore occupies at most one
worker, and another firm's single upload is picked next. A broken file is just one failed job; it never blocks the queue (evaluation check X9).

## What survives a restart

| State | After a restart |
|---|---|
| Accepted uploads (blob + rows) | Kept; still queued |
| Running jobs | Lease expires within 90 s, re-queued, resumed at their stage (extraction reused if already saved) |
| Ready documents and the index | Kept; searchable immediately |
| Answer cache | Kept (it is in SQLite); invalidated by `index_version` anyway |
| Sessions | Kept until expiry |
| In-flight HTTP requests | Lost; the client retries. Upload is idempotent by content hash. |

On the free demo host the data directory is the container's disk. A host rebuild wipes it, and the seed then re-creates the demo tenants and re-processes the fixtures (about 1 minute).
Mounting a volume at `PD_DATA_DIR` makes everything persistent.

## Fault injection (demo only, `PD_DEMO_FAULTS=1`)

Choose a fault in the Upload card's "simulate" selector, or send `simulate` with an upload:

| Fault | Effect | Expected outcome |
|---|---|---|
| `extract_transient_once` | The first extraction attempt raises a transient OCR outage | `retry_scheduled`, then Ready on attempt 2 |
| `index_transient_once` | The first indexing attempt fails **after** writing chunks | Retry reuses the extraction, replaces the chunks, then Ready with no duplicates |
| `index_transient_always` | Every indexing attempt fails | Failed in indexing after 3 attempts; Retry (which clears the fault) recovers |
