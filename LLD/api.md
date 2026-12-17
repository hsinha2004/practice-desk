# API and output contracts

Base path `/api`. JSON in, JSON out. An interactive OpenAPI page is served at `/api/docs`.

**Conventions**
- Auth: an HttpOnly, SameSite=Lax session cookie `pd_session`, set by login or sign-up.
- Every `POST`, `PUT`, `PATCH` and `DELETE` must send the header `X-Requested-With: practice-desk`. This is the CSRF guard; a request without it gets `403`.
- Anything outside your tenant or assignment gets **`404`**, never `403`, so ids cannot be probed. `403` is used only for "you are in this firm but your role cannot do this".
- Timestamps are Unix seconds (float). Ids are opaque strings (`doc_…`, `ws_…`, `firm_…`).

## Auth and onboarding

| Method + path | Body | Result |
|---|---|---|
| `POST /auth/signup` | `{email, password(≥8), name?, firm_name?, invite_token?}` | Without a token: creates a **new** firm, with the caller as owner. With a token: joins only the inviting firm, with the invited role (and workspace), and only if the email matches. Sets the cookie. `409` if the email already exists. |
| `POST /auth/login` | `{email, password}` | Sets the cookie. `401` on a wrong password, `429` after 10 failed attempts in 5 min (successful logins are not counted, so a shared demo account is not locked out). |
| `POST /auth/logout` | | Deletes the session server-side. |
| `GET /me` | | `{user, firms:[{id, name, role, workspaces:[{id, name}]}]}`: only the workspaces this user may open. |
| `POST /invites/{token}/accept` | | A signed-in user accepts an invite addressed to their email. |

## Firm administration (owner/admin)

| Method + path | Body | Result |
|---|---|---|
| `GET /firms/{firm}/members` | | Members with roles and assigned workspace ids, the workspaces, and pending invites |
| `POST /firms/{firm}/workspaces` | `{name}` | Creates a client workspace |
| `PUT /firms/{firm}/workspaces/{ws}/assignments/{user}` | `{assigned: bool}` | Assigns or unassigns a member to a client |
| `POST /firms/{firm}/invites` | `{email, role: accountant\|client\|admin, workspace_id?}` | `{invite_token, invite_path, expires_in_days: 7}`. A client invite requires a workspace. Only the owner may invite an admin. |

## Workspace: documents

| Method + path | Result |
|---|---|
| `GET /workspaces/{ws}` | Workspace, firm, your role, `index_version`, counts by status |
| `POST /workspaces/{ws}/documents` (multipart `files[]`, optional `simulate`) | **202**, with one result per file (below) |
| `GET /samples`, `POST /workspaces/{ws}/samples {path, simulate?}` | Lists the bundled fixtures or imports one through the **same** acceptance path |
| `GET /workspaces/{ws}/documents` | All documents with status, stage, progress, attempts, error, summary |
| `GET /workspaces/{ws}/documents/{doc}` | Above, plus `events` (the processing timeline) and the chunk count |
| `GET /workspaces/{ws}/documents/{doc}/extraction[?download=1]` | The extraction JSON (contract below). `409` before extraction exists. |
| `GET /workspaces/{ws}/documents/{doc}/pages/{n}.png` | The rendered page, rotated upright to match the citation coordinates |
| `GET /workspaces/{ws}/documents/{doc}/file` | The original bytes |
| `POST /workspaces/{ws}/documents/{doc}/retry` | Only for `failed` documents: resets attempts and resumes at the failed stage |
| `GET /workspaces/{ws}/export.json` | The whole workspace: every document with status and, for Ready ones, parties, invoice, warnings and flags |

Upload result per file:

```json
{"filename": "02_timber_handwritten_scan.pdf", "status": "accepted", "document_id": "doc_5bce…", "job_id": "job_…",
 "sha256": "b7c1446e…", "document_status": "queued"}
{"filename": "copy.pdf", "status": "duplicate", "document_id": "doc_5bce…", "document_status": "ready",
 "reason": "These exact bytes are already in this workspace; no new record was created"}
{"filename": "notes.txt", "status": "rejected", "code": "unsupported_type", "reason": "'.txt' is not supported; upload PDF, PNG or JPEG"}
```

Rejection codes, returned at upload time and never queued: `unsupported_type`, `unsupported_content`, `type_mismatch` (the extension
contradicts the magic bytes), `empty_file`, `too_large`, `workspace_pdf_limit`, `firm_queue_full`, `system_busy` (all firms together hold 1,000 waiting jobs), `bad_fault`.
A request body over 20 × 25 MB is refused with HTTP `413` by the middleware before the multipart parser reads it (`411` if it has no length).
Duplicate check, limits and insert run in one `BEGIN IMMEDIATE` transaction, so two parallel batches cannot pass the 50-PDF limit together.
Processing failure codes appear on the document with `failed_stage`. Extraction: `unreadable_pdf`, `encrypted_pdf`,
`empty_pdf`, `too_many_pages`, `unreadable_image`, `image_too_large`, `image_too_small`, `unreadable_page`, `time_budget`,
`ocr_unavailable`, `ocr_disabled` (OCR is turned off on this host, `PD_OCR_ENABLED=0`; permanent), `internal_error`. Indexing: `simulated_transient` or `internal_error`. A lost lease that hits the attempt cap gives `worker_lost`.

Document status values: `queued` → `processing` (with `stage`: `extract` or `index`, plus `pages_done/pages_total`) → `ready` | `failed` (with `failed_stage`: `extraction` or `indexing`).

## Workspace: questions

`POST /workspaces/{ws}/ask` with body `{question, document_id?}`. Leave `document_id` out to search all Ready documents in the workspace, or set it for one document.

```json
{
  "question": "…", "status": "answered | partial | not_found",
  "parts": [{
     "question": "Who supplied our steel", "intent": "supplier | manufacturer | gstin_role | gstin_entity | passage | directive",
     "status": "answered | not_found | partial",
     "answer": "Steel: Rivetlane Metals Distribution (seller on RM-071; 27 of 27 line items match).",
     "citations": [{"document_id": "doc_…", "title": "Invoice RM-071 · Rivetlane Metals Distribution", "filename": "…",
                    "page": 1, "bbox": [x0, y0, x1, y1], "text": "Legal name: Rivetlane Metals Distribution", "label": "Seller on …"}],
     "notes": ["Invoice RM-071 names Arcbeam Rolling Works as manufacturer, a different party from the seller …"],
     "conflicts": [{"relation": "overridden | different_value", "value": "30 calendar days", "page": 1, "heading": "1.2 …",
                    "text": "…", "document_id": "…", "bbox": […]}]
  }],
  "summary": "all parts joined",
  "evidence": [{"rank": 1, "title": "…", "page": 13, "section": "…", "heading": "13.2 Operative requirement",
                "passage": "full clause text", "answer_sentence": "the sentence used", "bbox": […], "score": 0.83,
                "matched_terms": ["deadline", "delay", "temperature"],
                "context": {"section": "…", "before": {"heading": "…", "text": "…"}, "after": {…}}}],
  "cache": {"hit": false, "key": "b04670cc812b9668", "index_version": 4, "age_seconds": 0, "hits": 0, "ttl_seconds": 900},
  "scope": {"ready": 4, "processing": 1, "failed": 0, "searched": [{"id": "…", "title": "…"}],
            "note": "Searched 4 ready document(s). 1 document(s) still processing are not included yet; results may change when they are ready."},
  "latency_ms": 24.3, "method": "extractive: structured facts + clause-level BM25 with re-ranking; no generative model",
  "workspace": {"id": "…", "name": "…", "firm_id": "…", "firm_name": "…"}
}
```

When evidence is missing, the part's `answer` starts with exactly **`Not found in the indexed documents.`** and carries no citations.

`GET /workspaces/{ws}/chat` returns the caller's last 50 questions **for this workspace only**.
`GET /workspaces/{ws}/search?q=…&document_id=…` returns raw ranked passages (no answer composition), for integrations and debugging.

## Operations

`GET /health` (no auth) returns `{ok, pipeline_version, answer_version}`. `GET /ops/metrics` (any signed-in user; aggregates only, no document
content, and only over the caller's own firms, so one firm learns nothing about another's activity) returns queue depth by state, oldest waiting age, firms with running jobs, processing p50/p95, query p50/p95 and cache hit ratio.

Download names (`?download=1`, `export.json`) are sent as RFC 5987 `filename*=UTF-8''…`, so Hindi or other non-Latin file and client
names work.

## Extraction output contract (`practice-desk/extraction@1`)

Coordinates: `bbox = [x0, y0, x1, y1]`, origin top-left, in PDF points for PDFs or pixels for images, **in the upright page**
(after any rotation correction, the same frame as `pages/{n}.png`). Page numbers are 1-based. Every field that has a value carries
`evidence = {page, bbox, text, ref}`, where `ref` is the id of the line or table row it came from.

```jsonc
{
  "document_id": "doc_…", "filename": "…", "sha256": "…", "pipeline_version": "extract-2026.12.4",
  "page_count": 2, "timing_seconds": 18.3,
  "doc_type": "invoice | credit_note | gst_registration | register | agreement | notice | receiving_record | other",
  "doc_type_label": "Invoice", "title": "Invoice CT-205 · Cedarline Timber Company",
  "pages": [{
    "page": 1, "width": 595.0, "height": 842.0,
    "route": "text_layer | mixed | ocr | ocr_fallback", "rotation_applied": 0, "ocr_mean_confidence": 0.989,
    "segments": [{"id": "p1-s12", "text": "…", "bbox": […], "conf": 0.97, "src": "text_layer | ocr", "ink": "print | pen (OCR only)"}],
    "blocks": [   // reading order
      {"type": "text", "id": "p1-b2", "bbox": […], "lines": [{"id": "p1-b2-l1", "text": "…", "bbox": […], "conf": 1.0}]},
      {"type": "table", "id": "p1-t1", "bbox": […],
       "header": [{"text": "Qty/UOM", "bbox": […]}],
       "rows": [{"id": "p1-t1-r4", "bbox": […], "cells": [{"text": "10 EA", "bbox": […], "conf": 0.99}]}]}
    ],
    "transcription": "page text in reading order; tables as | cell | cell | rows",
    "flags": [ /* same shape as review_flags, for this page */ ]
  }],
  "parties": [{"role": "seller | buyer | consignee | gst_registrant | manufacturer | carrier",
               "name": "Cedarline Timber Company", "aliases": [],
               "gstin": {"value": "05DEMOX0205T1ZX", "valid_format": true, "printed_as": "05DEMOX0205T1ZX"},
               "evidence": {"name": {…}, "gstin": {…}}, "heading": "SUPPLIER / BILLED FROM", "also_on_pages": [2]}],
  "invoice": {                       // null when the document is not an invoice or credit note
    "vendor":  {"status": "found", "value": "…", "evidence": {…}},
    "invoice_number": {"status": "found", "value": "CT-205", "evidence": {…}},
    "date": {"status": "found", "value": "2026-12-02", "printed_as": "02 DEC 2026", "assumption": "DD/MM", "evidence": {…}},
    "currency": {…}, "bill_to": {…}, "original_invoice_ref": {"status": "missing", "value": null},
    "line_items": [{"line_no": 1, "page": 1, "bbox": […], "row_id": "p1-t1-r1", "sku": "CT-001", "description": "…", "hsn": "4407",
                    "quantity": 10.0, "uom": "EA", "unit_price": 353.0, "tax_rate_percent": 18.0, "amount": 3530.0,
                    "min_confidence": 0.99, "missing": [], "warnings": []}],
    "line_item_tables": ["p1-t1", "p2-t1"],
    "page_subtotals": [{"label": "Page subtotal", "value": 139876.0, "printed_as": "139,876.00", "evidence": {…}}],
    "subtotal": {…}, "total": {"status": "found", "value": 273877.48, "label": "Amount due as printed", "printed_as": "…", "evidence": {…}},
    "taxes": [{"label": "IGST", "value": 41766.48, "evidence": {…}}], "charges": [{"label": "Freight", "value": …}],
    "reconciliation": {"status": "reconciled | mismatch | incomplete | no_line_items", "rows": 24, "sum_of_rows": 232036.0,
                       "rows_with_missing_amount": 0,
                       "checks": [{"check": "subtotal + taxes vs printed total", "computed": 273802.48, "printed": 273877.48,
                                   "difference": 75.0, "status": "mismatch"}]}
  },
  "warnings": [{"type": "total_mismatch | row_check | missing_field | gstin_format | review_regions | rotation | ocr_quality",
                "severity": "high | medium | info", "message": "…"}],
  "review_flags": [{"id": "flag-3", "type": "handwritten | low_confidence | illegible | overlapping_text | unrecognised_mark",
                    "page": 2, "bbox": […], "text": "Recheck freight - hold for review" /* null when withheld */,
                    "confidence": 0.977, "reasons": ["blue pen ink", "…"]}]
}
```

**Missing vs zero.** A value that is not printed is `null`, its key is listed in the row's `missing`, and a row warning says so.
A cell that is printed but does not read as a number (OCR gave "30 E4A") is also `null`, and its warning quotes what was read.
On OCR'd tables a SKU whose shape differs from the rest of its column (CT-03 among CT-001 … CT-024) gets a "possible OCR misread" row warning,
even when the engine was confident. Text-layer text set in a handwriting-style font is a `handwritten` review flag.
A printed `0` or `0.00` is the number `0.0`. Totals are never computed into a printed field: when the sum of rows differs from the printed
figure, the printed value stays as printed and a `mismatch` check plus a high-severity warning report the difference.
