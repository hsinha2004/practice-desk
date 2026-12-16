# Practice Desk: Low-Level Design

| Document | Contents |
|---|---|
| [api.md](api.md) | HTTP API contracts, error codes, the extraction JSON output contract and the answer contract |
| [data-model.md](data-model.md) | Tables, keys and ER diagram; what lives on disk |
| [access-control.md](access-control.md) | Roles, the access check every route uses, sessions, CSRF, invites |
| [jobs.md](jobs.md) | Document statuses, the job state machine, retry, lease and dedup rules, restart behaviour, fault injection |
| [citations-and-retrieval.md](citations-and-retrieval.md) | How every field and answer maps to a document, page and box; chunking, ranking, abstention, the reuse cache |
| [sequence.md](sequence.md) | Upload-to-search sequence diagram, and query during processing |

Code map:

| Module | Responsibility |
|---|---|
| `app/main.py` | HTTP routes, CSRF and security headers, static UI |
| `app/auth.py` | Password hashing, sessions, `require_firm_role`, `require_workspace` |
| `app/ingest.py` | Upload acceptance: sniff, limits, sha256 dedup, blob write, document + job insert |
| `app/worker.py` | Claim (fair, leased), extract stage, index stage, publish, retry, recovery |
| `app/extract/pipeline.py` | Per-page routing (text layer / mixed / OCR), page records, review flags |
| `app/extract/ocr.py` | RapidOCR adapter: rotation detection, ink colour, unrecognised-ink detection |
| `app/extract/layout.py` | Rows, header-anchored tables, XY-cut reading order, transcription |
| `app/extract/fields.py` | Document type, parties by role, invoice fields, line items, totals, reconciliation |
| `app/search/chunker.py` | Chunks (clauses, blocks, table rows, field summaries, annotations), boilerplate marking, facts |
| `app/search/index.py` | Invisible chunk + FTS + facts write |
| `app/search/retrieve.py` | Concepts and synonyms, FTS candidates, re-ranking, best sentence, surrounding context |
| `app/search/answer.py` | Question splitting, structured intents, passage answers, conflicts, cache, scope |
