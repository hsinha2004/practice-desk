# Reviewer guide

This page follows the brief's own structure: the five demonstrations it asks for, then each weighted evaluation area with
where to see it, what checks it automatically, and where it is designed and built. Everything below runs on the live demo
with no install.

- **Live demo:** https://practice-desk-he0j.onrender.com. It is on a free host that sleeps after 15 idle minutes, so the
  first visit can take about a minute. It resets to the seeded state each time it wakes.
- **Password** for every demo account: in the private submission form. It is never in this repository.
- **Check the deployed demo against the five demonstrations with one command** (31 checks, about a minute; it asks for
  the password, or reads `PD_DEMO_PASSWORD`):

  ```bash
  pip install httpx pymupdf
  python -m eval.demo_check https://practice-desk-he0j.onrender.com
  ```

  It adds a few small documents to Juniper Transit and one throwaway firm.
- **Full evaluation and tests, locally:** `python -m eval.run_eval` (30 checks; results in [`EVALUATION.md`](EVALUATION.md))
  and `pytest -q` (60 tests).

| Account | Firm | Role | Opens |
|---|---|---|---|
| `priya@ledgerline.test` | Ledgerline Associates | Owner | Juniper Transit, Meridian Venue Works, Cedar Fulfilment, Team and clients |
| `arjun@ledgerline.test` | Ledgerline Associates | Accountant | Juniper Transit, Cedar Fulfilment |
| `meera@ledgerline.test` | Ledgerline Associates | Accountant | Meridian Venue Works only |
| `ops@junipertransit.test` | Ledgerline Associates | Client user | Juniper Transit only |
| `sam@harbourview.test` | Harbourview Tax Partners | Owner | Pine Studio |

On the sign-in page, clicking an account fills in its email. Use a private window to be a second person at the same time.

## The five demonstrations

### 1. A selectable-text invoice and a scanned invoice

As **priya**, open **Juniper Transit → Documents**.

1. Open **Invoice NST-441 · Northforge Steelworks** (text layer). *Overview* shows vendor, invoice number, date, currency,
   total, parties by role, and reconciliation **reconciled**. *Line items (30)* shows description, quantity, unit price and
   amount. Click any row or field and it is circled on the page image.
2. Open **Invoice CT-205 · Cedarline Timber Company** (two-page scan, no text layer). Reconciliation shows **mismatch**: the
   printed total 273,877.48 is kept as printed, and the +75.00 difference from the rows is reported, not corrected.
   *Review flags* shows the handwritten note "Recheck freight - hold for review" on page 2 with its box. Page 1's note is
   written over print, so it is flagged for review instead of being guessed.
3. *Transcription* gives each page in reading order with its tables. *JSON* gives the export, where every value carries
   `{page, bbox, text}` and missing values are `null`, never `0`. *Overview* lists the route each page took (text layer or
   OCR), and *Processing timeline* lists every processing step.

Also: **Invoice JT-2026-014** in Juniper has a table that `pdftotext -layout` scrambles; here it keeps its columns. As
**sam**, Pine Studio's PNG invoice reports its +10.00 mismatch.

On the free host, OCR is off because one scanned page needs more memory than the host has. The bundled scans were OCR'd by
the same pipeline when the image was built, and the timeline says so. Any text PDF you upload is processed live. A new scan
fails at once with `ocr_disabled`, and the upload box warns about this beforehand. Run locally or with Docker for live OCR.

*Checked by:* `demo_check` demonstration 1; [`EVALUATION.md`](EVALUATION.md) X1 to X9; `tests/test_extraction.py`.

### 2. A buried clause in the 24-page agreement, and a question left unanswered

As **arjun** or **priya**, open **Cedar Fulfilment → Ask & evidence**.

1. Click the example question that starts "What is the claim deadline…" and ask. The answer is
   **14 calendar days** after the scheduled delivery date, cited to clause 13.2 on **page 13**. The 30-day rule in clause 1.2
   on page 1 is listed as overridden rather than hidden. The second part says the service notice does not state a
   deadline, and cites it. *Evidence* lists the ranked clauses with their section and the text around them: 7 passages,
   not the whole agreement.
2. Click a citation. It opens the page with the clause circled.
3. Ask "What is the late payment interest rate?". The answer is **Not found in the indexed documents.**, with no citation.

Also, in Juniper: "What GSTIN belongs to the manufacturer of the safety shoes?" names the manufacturer Lockstep and says its
GSTIN is not found. It does not borrow the seller Dockstep's GSTIN.

*Checked by:* `demo_check` demonstration 2; EVALUATION Q4 to Q7; `tests/test_answers.py`.

### 3. Upload while querying, a duplicate, and a bad file

As **priya**, in **Juniper Transit → Documents**:

1. In *Bundled demo fixtures…*, choose `03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf` and click
   **Import sample**. Samples go through the same upload path as a file you drop. The upload is acknowledged at once with
   a document id, and its status moves through Queued and Processing to Ready.
2. Straight away, on *Ask & evidence*, ask "How many pallets of thermal sleeves were accepted?". Answers come only from Ready
   documents. While the new file is processing, the scope note says "1 document(s) still processing are not included yet".
   This host takes only a few seconds, so ask straight after importing. Once it is Ready, ask again. The answer cites the receiving log, page 2, and is marked **Fresh computation** because the
   index version went up.
3. Import `01_Juniper_Transit/01_steel_tax_invoice.pdf`. It is reported as **duplicate** of the existing document, with no
   new record and no second search hit.
4. Import `04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf`. It shows **Failed in extraction
   [unreadable_pdf]** after one attempt, and everything else keeps working.
5. Recovery: in **Cedar Fulfilment**, set the fault menu to *Simulate: transient extraction outage (1st attempt)* and
   import `04_OCR_And_Recovery/01_text_invoice.pdf`. The *Processing timeline* shows `retry_scheduled` and then Ready.
   With *indexing keeps failing* and another sample, such as
   `02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf`, the document ends **Failed in indexing** after
   3 attempts. **Retry** then resumes at indexing and reuses the saved extraction.

If someone has already imported a file into that workspace since the demo woke, you will see *duplicate*: that is the
dedup rule working. Pick another sample or workspace.

*Checked by:* `demo_check` demonstration 3; EVALUATION B1 to B6; `tests/test_ingest.py`, `tests/test_jobs.py`.

### 4. A short evaluation

[`EVALUATION.md`](EVALUATION.md) has 30 repeatable checks across extraction (X), retrieval (Q), reuse (C), reliability
(B) and access (A). Each one gives the input, expected result, observed result and a note, and the page ends with
limitations. To see reuse live, ask the same question twice: the second answer is marked **Reused answer** with its key,
index version, age and hit count. The cache key is firm + workspace + normalised question + scope + index version +
pipeline and answer versions. A document turning Ready raises the index version, so the next answer is computed fresh.

*Checked by:* `demo_check` demonstration 4; EVALUATION C1, C2, B2; `tests/test_answers.py::test_cache_reuse_and_invalidation`.

### 5. Two firms and client boundaries

1. Window A as **arjun**: **Juniper Transit → Ask**, "Who supplied our steel?" gives **Northforge Steelworks**.
2. Private window B as **meera**: **Meridian Venue Works → Ask**, same question, gives **Rivetlane Metals Distribution**,
   with a note that the bill names **Arcbeam** as manufacturer, a different party. The full example question adds
   Arcbeam's GSTIN, cited to its registration separately from the bill. The answers differ because each workspace
   searches only its own Ready documents, and the cache key includes the workspace.
3. In window A, copy a citation link. Open it in window B as meera (same firm, not assigned to Juniper), then sign in as
   **sam** (another firm) and open it again. Both get **Access denied**. The server returns 404 for the document, file,
   page image, extraction, export and ask.
4. As priya, import a sample into a Ledgerline workspace, and as sam ask in **Pine Studio** while it processes. Sam's
   answers come straight back, from Pine Studio's documents only.
5. Self-serve: **Create one** on the sign-in page always makes a new, empty firm, even under an existing firm's name.
   As priya, **Team and clients** creates client workspaces, assigns accountants and client users, and invites by email.

*Checked by:* `demo_check` demonstration 5; EVALUATION Q3, A1 to A4, B7; `tests/test_access.py`.

## By evaluation area

### Extraction accuracy, table structure and traceable evidence (20%)

| The brief asks for | Where to see it | Checked by | Design and code |
|---|---|---|---|
| PDF, PNG and JPEG; limits documented; bad input rejected clearly | Upload box; a failed row shows its code | `test_ingest.py` (type from bytes, limits), X9 | [README input limits](README.md#input-limits), `app/ingest.py` `sniff`, `accept` |
| Page-by-page transcription in reading order, columns and table relationships kept | *Transcription* tab | X3, X6 (173-row register) | [HLD 4](HLD/README.md#4-pipeline-choice-why-this-extraction-design), `app/extract/layout.py` |
| Scans, mixed pages and a readable handwritten note recognised; unclear regions flagged, not guessed | *Review flags*, timeline routes | X2, X5 (rotated photo), X7, X8 | `app/extract/ocr.py`, `pipeline.py` |
| Vendor, number, date, currency, line items, total; missing is not zero; mismatches reported | *Overview*, *Line items* | X1, X2, X4, `test_missing_is_not_zero_and_mismatch_is_reported` | `app/extract/fields.py` `extract_invoice`, `reconcile` |
| Every field, row and flag traced to document, page and box; JSON export | Click any field; *JSON*; *Export workspace JSON* | `test_every_segment_has_page_and_box` | [LLD extraction contract](LLD/api.md#extraction-output-contract-practice-deskextraction1), [citation mapping](LLD/citations-and-retrieval.md#1-citation-mapping) |
| How clean text, dense tables and difficult images are handled, and when OCR runs | Timeline per page | | [HLD 4](HLD/README.md#4-pipeline-choice-why-this-extraction-design), [HLD 8](HLD/README.md#8-degradation-ocr-or-model-slow-or-unavailable) |

### Background processing, reliability and scale design (25%)

| The brief asks for | Where to see it | Checked by | Design and code |
|---|---|---|---|
| Stable id at once; Queued, Processing, Ready, Failed; failure stage shown | Documents list; *Processing timeline* | `test_happy_path_transitions` | [LLD jobs](LLD/jobs.md#document-status-what-users-see-vs-job-state-what-workers-use), `app/main.py` `upload` |
| Ready documents stay searchable; no partial index served | Scope note on *Ask* | B2, `test_processing_documents_are_not_searchable` | [LLD sequence](LLD/sequence.md#query-during-processing-brief-demo-3), `app/worker.py` `_stage_index` (publish) |
| Same bytes is a duplicate; same name with new bytes is a new document; safe retries | Import a sample twice | B1, B4, `test_ingest.py`, `test_index_retry_does_not_duplicate_output` | [LLD dedup rules](LLD/jobs.md#dedup-rules) |
| Broken files do not block others; one safe recovery path; bounded retries; restart survival | Fault menu, **Retry** | B3, B5, B6, `test_expired_lease_is_recovered`, `test_late_worker_cannot_publish_after_losing_lease` | [LLD retry rules](LLD/jobs.md#retry-rules), [what survives a restart](LLD/jobs.md#what-survives-a-restart), `app/worker.py` |
| Load assumptions; what scales separately; backlog and query signals | **Operations** page | `test_metrics_cover_only_the_callers_firms` | [HLD 3](HLD/README.md#3-assumptions), [5](HLD/README.md#5-backlog-and-query-signals), [6](HLD/README.md#6-capacity-plan), [10](HLD/README.md#10-scale-out-path-no-contract-changes) |
| One busy firm cannot starve others; OCR or model slow or down | Demonstration 5, step 4 | B7, `test_fair_claiming_across_firms`, `test_queue_caps_per_firm_and_overall` | [HLD 7](HLD/README.md#7-shared-resource-limits-noisy-neighbour-protection), [HLD 8](HLD/README.md#8-degradation-ocr-or-model-slow-or-unavailable), `app/worker.py` `claim` |
| Storage, indexing and cost trade-offs | | | [HLD 9](HLD/README.md#9-cost-trade-offs) |

### Multi-tenant full-stack workflows and access control (20%)

| The brief asks for | Where to see it | Checked by | Design and code |
|---|---|---|---|
| Firm is a tenant; sign-up never joins another firm; solo practice | **Create one** on sign-in | A4, `test_signup_creates_isolated_firm` | [LLD access control](LLD/access-control.md#sessions-sign-up-invites-csrf) |
| Owner or admin creates workspaces, assigns and invites | **Team and clients** (priya) | `test_invite_flow_grants_only_the_invited_workspace`, `test_client_user_cannot_administer` | `app/main.py` `create_workspace`, `set_assignment`, `invite` |
| Accountants switch among assigned clients; client users stay in their own | Client switcher in the top bar (arjun, ops) | A3 | [LLD roles](LLD/access-control.md#roles) |
| Active firm and client always visible | Top bar on every page | | `web/app.js` `shell` |
| Server-side boundaries for files, status, extraction, chat, search, exports, citation links | Copy a citation link to meera or sam | A1, A2, `test_denied_users_get_404_everywhere`, `test_document_id_from_other_workspace_is_404` | [LLD the single check](LLD/access-control.md#the-single-check), `app/auth.py` `require_workspace` |
| Switching clients does not reuse chat context | Ask in Juniper, switch to Cedar | Q3, `test_chat_history_is_per_workspace` | [LLD client switching](LLD/access-control.md#client-switching) |

### Retrieval quality, citations and honest no-answer behaviour (15%)

| The brief asks for | Where to see it | Checked by | Design and code |
|---|---|---|---|
| Ranked evidence from Ready documents in the selected workspace; one document or all | *Scope* menu on *Ask* | `test_single_document_scope` | [LLD retrieval](LLD/citations-and-retrieval.md#3-retrieval-and-re-ranking), `app/search/retrieve.py` |
| Answer with passage, section and context, and a navigable page citation | *Evidence* list; click a citation | Q1, Q4 | [LLD answer composition](LLD/citations-and-retrieval.md#4-answer-composition), `app/search/answer.py` |
| Bill-to, seller, manufacturer and GST registrant kept apart; no inferred GSTIN | Meridian and Juniper questions | Q1, Q2, Q7, `test_roles_kept_separate_and_gstin_from_registration` | `app/search/answer.py` `answer_supplier`, `answer_gstin_role` |
| A buried clause found despite similar early sections, without sending the whole agreement | Cedar deadline question | Q4, `test_buried_clause_with_precedence` | `app/search/chunker.py` (boilerplate marking) |
| "Not found in the indexed documents"; conflicts and amendments shown | Late-payment question; *conflicts* | Q5, Q6, Q8, `test_not_found` | [LLD answer composition](LLD/citations-and-retrieval.md#4-answer-composition) |
| One reused piece of work: key, scope, limits, invalidation, reuse labelled | **Reused answer** / **Fresh computation** badge | C1, C2, `test_cache_reuse_and_invalidation`, `test_cache_key_includes_model_versions` | [LLD reuse cache](LLD/citations-and-retrieval.md#5-reuse-cache-repeatable-piece-of-work), `answer.py` `cache_key` |

### Deployment, repeatable tests and clarity of HLD/LLD (20%)

| Deliverable | Where |
|---|---|
| Live demo without installing anything | https://practice-desk-he0j.onrender.com, checked by `python -m eval.demo_check` |
| Source, dependency setup, config example without secrets | `app/`, `web/`, `requirements.txt`, `requirements-dev.txt`, [`.env.example`](.env.example), `Dockerfile`, `render.yaml` |
| README, API or output contract, test instructions, local run | [README](README.md#run-locally), [LLD/api.md](LLD/api.md), interactive docs at `/api/docs` |
| HLD: system diagram with firm and client boundaries; scale assumptions, signals, capacity, shared limits, cost | [HLD/README.md](HLD/README.md), sections 1 and 3 to 10 |
| LLD: API, data model, access checks, job states, retry and dedup, citation mapping, upload-to-search sequence diagram | [LLD/README.md](LLD/README.md): [api](LLD/api.md), [data-model](LLD/data-model.md), [access-control](LLD/access-control.md), [jobs](LLD/jobs.md), [citations-and-retrieval](LLD/citations-and-retrieval.md), [sequence](LLD/sequence.md) |
| Repeatable checks and an implementation note | [EVALUATION.md](EVALUATION.md), [IMPLEMENTATION_NOTES.md](IMPLEMENTATION_NOTES.md), `tests/`, `eval/` |
| Tools and APIs disclosed | [README disclosure](README.md#tools-libraries-and-ai-assistance-disclosure) |

## What does not work, or works differently

- **Live OCR on the free host:** off, for the memory reason above. The bundled scans work. A new scan needs a local or
  Docker run, where OCR is on.
- **Handwriting written over print** is flagged for review, not transcribed. A dense SKU on a skewed scan can be misread
  (CT-003 read as CT-03). The row is then flagged, by low confidence or because the code's shape differs from the rest of
  its column, but the misread text is not corrected. Both are listed in [EVALUATION.md](EVALUATION.md#limitations-observed).
- **Ambiguous questions:** "What is the total amount due?" in a workspace with several invoices answers from the best match
  and notes the others. Name the invoice, or ask from its page, to pick one.
- **Answers are extractive:** they quote the cited sentence and facts rather than paraphrasing them.
- **One node:** SQLite and one worker process. The HLD gives the path to Postgres, object storage and separate workers
  without changing the API.
