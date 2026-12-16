# Practice Desk

Practice Desk is a multi-tenant web app for accounting firms. A firm uploads a client's PDFs and scans. Background workers turn them into
**cited, structured data**: page-by-page transcription, tables, invoice fields, parties by role, and flags for handwriting or illegible text.
Accountants can then **ask questions that are answered only from that client's processed documents**. Every answer links to the
document, page and highlighted region it came from, and says "Not found in the indexed documents" when the evidence isn't there.

- **Live demo:** https://practice-desk-he0j.onrender.com (Render free plan: the first visit after 15 idle minutes takes about a minute
  to wake; see [Deploy](#deploy) for what that host can and cannot do). The demo credentials are in the private submission form.
- **Release:** tag [`v1.3.0`](https://github.com/hsinha2004/practice-desk/releases/tag/v1.3.0); the live demo is deployed from that commit
- **Design:** [`HLD/`](HLD/README.md) covers architecture, tenancy, capacity, signals, degradation and cost. [`LLD/`](LLD/README.md) covers API, data model, access checks, job states, citations and sequence.
- **Evaluation:** [`EVALUATION.md`](EVALUATION.md) has 30 repeatable checks (30 pass), with input, expected, observed and a note for each, plus the limitations found.
- **Implementation note:** [`IMPLEMENTATION_NOTES.md`](IMPLEMENTATION_NOTES.md)

## What it does

| Area | Highlights |
|---|---|
| Tenancy | A firm is a tenant. Sign-up always creates a new firm; joining a firm needs an email-bound invite. Owners and admins create client workspaces and assign accountants; client users see only their own workspace. Any request outside your scope returns **404** across files, status, extraction, chat, search, exports and citation links. The active firm and client are always shown in the top bar. |
| Extraction | Each page goes to the text layer (PyMuPDF) or local OCR (RapidOCR PP-OCR, CPU), including mixed pages. Rotation is detected and skew corrected. Tables are found from their headers, so header, row and total relationships survive (even where `pdftotext -layout` scrambles them). Invoice fields (vendor, number, date, currency, line items with quantity, unit price and amount, totals) are extracted with **page + bbox + text** on every field. Missing values are `null` and never zero. Printed totals are **reconciled, not corrected**: the CT-205 +75.00 and QP +10.00 mismatches are reported. Handwriting, low-confidence and illegible regions are flagged; text below 0.60 confidence is withheld rather than guessed. |
| Background processing | Uploads return `202` with a stable id at once. Status goes Queued → Processing (stage and page progress) → Ready or Failed (in extraction or indexing). Dedup is by `sha256` per workspace. Jobs use leases with recovery, bounded retries with backoff, checkpointed stages, and an atomic publish so a partial index is never searchable. Claiming is fair across firms. Fault injection lets you watch recovery live. |
| Questions | Answers use only Ready documents in the selected workspace, or a single document. Seller, bill-to, manufacturer and GST registrant are kept separate, and a GSTIN is never borrowed from another party. Buried clauses are found by clause-level retrieval with boilerplate suppression. Overrides, conflicts and amendments are surfaced. Each answer carries ranked evidence with its section and surrounding context. A scope note says what was and wasn't searched. |
| Reuse | Answers are cached per firm, workspace, question, scope, index version and model version. The cache has a TTL and a size bound, is invalidated when the index changes, and every response is labelled "Reused answer" or "Fresh computation". |

## Demo walkthrough (maps to the brief's required demonstrations)

Sign in with the demo accounts from the submission form. The seeded tenants:

| User | Role | Sees |
|---|---|---|
| `priya@ledgerline.test` | Owner, **Ledgerline Associates** | Juniper Transit, Meridian Venue Works, Cedar Fulfilment |
| `arjun@ledgerline.test` | Accountant | Juniper Transit, Cedar Fulfilment |
| `meera@ledgerline.test` | Accountant | Meridian Venue Works only |
| `ops@junipertransit.test` | Client user | Juniper Transit only |
| `sam@harbourview.test` | Owner, **Harbourview Tax Partners** (second firm) | Pine Studio |

1. **Text and scanned invoices.** In Juniper Transit, open *Invoice NST-441* (text) and *Invoice CT-205* (2-page scan). Check the line items,
   reconciliation (CT-205 shows the **+75.00** printed-total mismatch), the handwritten "Recheck freight" note in *Review flags*, and click any
   row or field to highlight it on the page image.
2. **Buried clause and an unanswered query.** In Cedar Fulfilment, open *Ask* and use the chip "What is the claim deadline…". The answer is **14 calendar
   days** (§13.2, p.13), overriding the 30-day standard in §1.2, and the notice does not state a deadline. Then ask "What is the late payment
   interest rate?", which returns *Not found in the indexed documents*.
3. **Upload during a query.** Upload a file (or *Import sample*, for example the receiving log into Juniper) and ask a question straight away. The scope
   note says "1 document still processing… not included yet". When it turns Ready, ask again: the new document is cited and the cache badge shows a
   fresh computation. Upload the same file again and it shows **duplicate**, with no new record. Import `corrupted_invoice_expected_failure.pdf`:
   it shows **Failed in extraction [unreadable_pdf]** and everything else keeps working. Choose a *Simulate* fault to watch retries.
4. **Evaluation.** See `EVALUATION.md`. Ask the same question twice to see the **Reused answer** badge with key, age and hit count.
5. **Two firms.** Ask "Who supplied our steel?" in Juniper (**Northforge Steelworks**) and in Meridian (**Rivetlane Metals Distribution**, with
   manufacturer Arcbeam named separately). Copy a citation link from Juniper and open it as `meera@…` (same firm, unassigned) or `sam@…`
   (other firm): both get *Access denied* (404). While Ledgerline's uploads process, sign in as `sam@…` in a second browser and ask
   questions: Harbourview's answers stay instant (evaluation check B7).

The **Operations** page shows queue depth, oldest waiting job, per-firm running jobs, p50/p95 latencies and the cache hit ratio, for the firms you belong to only.

## Run locally

Requires Python 3.12+ (tested on 3.13). No system packages, no API keys.

```bash
python -m venv .venv
. .venv/bin/activate                # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                # optional; defaults work. Set PD_DEMO_PASSWORD.

# two processes: API and background worker (separate terminals)
uvicorn app.main:app --port 8000
python -m app.worker
# open http://localhost:8000. The first start seeds the demo firms and queues the fixtures (about 1 minute to process).
```

Or with Docker, the same image the demo runs:

```bash
docker build -t practice-desk .
docker run -p 7860:7860 -e PD_DEMO_PASSWORD=choose-one -v practice-desk-data:/data practice-desk
# open http://localhost:7860
```

## Deploy

**Live demo: Render free plan,** from [`render.yaml`](render.yaml) (Blueprint: New → Blueprint → this repository). Render builds the
`Dockerfile`, generates the demo password itself (`PD_DEMO_PASSWORD`, see the service's Environment tab; never in the repo), and serves
`https://<name>.onrender.com`. The free plan has 512 MB of memory and 0.1 CPU, and sleeps after 15 minutes idle (about a minute to wake;
the demo then re-seeds in seconds). One scanned page needs 400–950 MB to OCR, so the demo runs with `PD_OCR_ENABLED=0`:
- the bundled fixtures, including every scan and photo, work fully: their extraction comes from `prebuilt/`, produced by the same
  pipeline in the same image (`python -m scripts.prebuild prebuilt`), matched by sha256 and pipeline version, and labelled in each
  document's processing timeline;
- any text-layer PDF uploaded live is processed normally;
- a new scan uploaded live fails at once with `ocr_disabled`, and the upload box says so beforehand.

Any host with about 1 GB per worker thread runs everything live: build the `Dockerfile`, set `PD_DEMO_PASSWORD`, and leave OCR on.
With a Hugging Face PRO account, `python deploy/deploy_hf.py` (after `hf auth login`) creates such a Space (2 vCPU, 16 GB). A public deployment
(`PD_SECURE_COOKIES=1`) refuses to create demo users without `PD_DEMO_PASSWORD`, so the default password in this repo never works there.

## Tests and evaluation

```bash
pytest -q                     # 51 tests: dedup, queue caps, status transitions, retries/idempotency, lease recovery + heartbeat, fairness,
                              # access control over HTTP, download names, size limits, extraction validation (missing vs zero, mismatch), answers, cache
python -m eval.run_eval       # 30 end-to-end checks on all fixtures; writes EVALUATION.md + eval/results.json (~2 min)
```

## Input limits

| Limit | Default | Behaviour |
|---|---|---|
| Types | PDF, PNG, JPEG, checked by magic bytes, not only the extension | `unsupported_type`, `unsupported_content`, `type_mismatch` |
| File size | 25 MB | `too_large` |
| Pages per PDF | 60 | `too_many_pages` (Failed in extraction) |
| Image size | 40 MP max, 50 px min side | `image_too_large`, `image_too_small` |
| PDFs per client workspace | 50 | `workspace_pdf_limit` |
| Files per upload batch | 20 | HTTP 400; a request body larger than 20 × 25 MB is refused with HTTP 413 before it is read |
| Queued jobs per firm | 200 | `firm_queue_full` |
| Queued jobs, all firms together | 1,000 | `system_busy` (open sign-up cannot flood the workers) |
| Unreadable or encrypted or empty PDF | | `unreadable_pdf`, `encrypted_pdf`, `empty_pdf` (Failed in extraction, no retries) |

All limits can be configured through environment variables (`.env.example`).

## API and output contract

The full contract is in [`LLD/api.md`](LLD/api.md); interactive docs are at `/api/docs`. Summary:

- `POST /api/workspaces/{ws}/documents` (multipart `files[]`) returns `202` with a result per file: `accepted`, `duplicate` or `rejected` + `code`.
- `GET /api/workspaces/{ws}/documents[/{id}]` returns status, stage, progress, attempts, error and the processing timeline.
- `GET /api/workspaces/{ws}/documents/{id}/extraction` returns the JSON export (`practice-desk/extraction@1`): pages, then blocks (text lines or tables with
  header, rows and cells), parties, invoice, line items, reconciliation, warnings and review flags. Every value has `{page, bbox, text}`.
- `POST /api/workspaces/{ws}/ask {question, document_id?}` returns the parts with citations, conflicts, ranked evidence with context, the cache block and the scope note.
- `GET /api/workspaces/{ws}/export.json` returns the whole workspace.

## Pipeline choice (short version)

Use the text layer when it exists: it is exact and takes milliseconds. Use local OCR only for pages, or image regions, that need it.
The same layout engine runs on both routes, so tables, reading order and citations behave the same way.
Nothing leaves the server (privacy), there is no per-page cost, and output is deterministic. Uncertain text is flagged rather than guessed.
Answers are extractive: they never contain a value that is not in a cited source. The reasoning and the alternatives are in [`HLD/README.md`](HLD/README.md#4-pipeline-choice-why-this-extraction-design).

## Repository layout

```
app/            FastAPI app, auth, ingest, worker, config
app/extract/    pipeline (routing), ocr (RapidOCR adapter), layout (tables/reading order), fields (invoice/party extraction)
app/search/     chunker, index, retrieve (ranking), answer (composition + cache)
web/            single-page UI (vanilla JS, no build step)
tests/          pytest suite
eval/           evaluation harness → EVALUATION.md
fixtures/       synthetic demo fixtures supplied with the assignment
HLD/  LLD/      design documents
Dockerfile, start.sh, requirements*.txt, .env.example
```

## Tools, libraries and AI assistance (disclosure)

- **Runtime libraries:** FastAPI, Starlette, Uvicorn, python-multipart, Pydantic; **PyMuPDF** (PDF text and rendering, AGPL-3.0);
  **RapidOCR** with PaddleOCR PP-OCR ONNX models (Apache-2.0) on **ONNX Runtime**; OpenCV (headless), Pillow, NumPy; SQLite with FTS5
  (Python standard library).
- **No external APIs or hosted models** are called at runtime. OCR models are bundled into the image at build time.
- **Development tools:** pytest, httpx, Docker, Mermaid (diagrams in the docs).
- **AI assistance:** the code, tests and documents were developed with an AI coding assistant (**Claude Code**, Anthropic), with design
  decisions, debugging against the fixtures, and verification (tests, evaluation, browser checks) done iteratively in that workflow.
- **Hosting:** see the demo link above (free tier, single container).

## Security and privacy notes

No secrets are in the repository: the demo password and all settings come from the environment. Passwords are hashed with scrypt, and session
and invite tokens are stored only as hashes. A CSRF header is required on writes. The CSP is `script-src 'self'`, and all document text is rendered as
text nodes. Logs contain ids and error codes, never document content. Fixtures are the synthetic files supplied with the assignment.

## Known limitations

See *Limitations observed* in [`EVALUATION.md`](EVALUATION.md#limitations-observed). In short: handwriting written over printed text is flagged rather than transcribed;
SKU characters on skewed scans may be misread (flagged as low confidence); answers are extractive rather than paraphrased; and the demo runs on one node
(SQLite), with the scale-out path described in the HLD.
