# Implementation note

## Approach

I started from the fixtures, not the framework. Before writing code I rendered every fixture page, read the text layers, and
worked out the ground truth for each trap:

- the +75.00 printed-total error on CT-205
- the +10.00 error on QP-2026-031
- Dockstep (seller) vs Lockstep (manufacturer, with no GSTIN anywhere)
- Rivetlane (seller) vs Arcbeam (manufacturer, whose GSTIN is only on its registration, alongside a trade-name alias)
- the 14-day rule in §13.2 that overrides §1.2's 30 days, surrounded by near-identical boilerplate sections
- a notice that explicitly does *not* state the deadline
- `pdftotext -layout` scrambling the JT-2026-014 table
- a 90°-rotated photo
- a 59-byte corrupt PDF

The evaluation checks are those traps. The application has no per-fixture logic; the fixtures only appear in `seed.py` and `eval/`.

## Key decisions and trade-offs

1. **Geometry first.** Both PDF words and OCR lines become *segments with boxes*, and one layout engine builds rows, header-anchored
   tables and an XY-cut reading order. This is what preserves column order and the header, row and total relationships, and it is why every field can
   carry a precise box. Skewed scans needed two refinements: rows are clustered by centre line, and OCR boxes are deskewed for
   layout, with the true boxes restored for citations.
2. **Flag, don't guess.** OCR confidence is split into three bands (withheld below 0.60, flagged below 0.85). Pen ink is detected by colour, and ink with no
   recognised text becomes an "unrecognised mark". Printed totals are kept as printed and reconciled at three levels.
3. **Extractive answers over an LLM.** The brief rewards verifiability and abstention. Structured intents (supplier, manufacturer, GSTIN by
   role or entity) are answered from extracted facts, with the role made explicit. Everything else uses clause retrieval with a coverage-based
   abstention threshold. An LLM could later rephrase the *same* cited evidence; the cache key already carries an answer-model version.
4. **A database-backed job queue instead of an in-memory one.** One table has explicit states, leases, attempts and a stage checkpoint. That gives crash recovery,
   bounded retries, idempotent re-runs and an honest UI status without extra infrastructure. Publishing is a separate transaction, so a
   half-written index is never visible.
5. **SQLite + FTS5.** It suits a free-tier single container, and WAL mode gives concurrent reads during processing. The HLD documents the move to
   Postgres, object storage and a separate queue, with the same contracts.
6. **404 for every out-of-scope access**, and `firm_id` plus `workspace_id` repeated in every query rather than trusting a single check.

## What was hard

- **Skewed OCR tables** (CT-205): rows merged until centre-line clustering and deskewed layout boxes were added.
- **Parties:** a role heading must own only the content below it *in its own box*. Reading-order text alone mixed up the seller and dispatch
  boxes, so party extraction is geometric.
- **Buried clause:** BM25 alone ranks the boilerplate-heavy early sections first. Boilerplate sentences are detected (they appear in three or more
  chunks), moved to a low-weight column, and never used as answer sentences. Concept coverage and a duration-intent bonus do the rest.
- **The handwritten note over print** on CT-205 page 1 cannot be read reliably by PP-OCR. It is flagged instead (see Limitations).

## Verification

- `pytest`: 60 tests (ingest, dedup and queue caps, job transitions, retries and idempotency, lease recovery, a late worker cannot publish, fairness,
  ready-only search, HTTP access control for five roles, sign-up and invite isolation, CSRF, extraction validation, answers, cache).
- `python -m eval.run_eval`: 30 end-to-end checks; all pass (see `EVALUATION.md`).
- `python -m eval.demo_check <url>`: the brief's five demonstrations, 31 checks over HTTP against a running deployment.
- Manual browser checks of the UI (viewer overlays, citation navigation and highlight, cache badges, access-denied view) and of the Docker image.

## Next steps with more time

- A handwriting-specific recogniser (for example TrOCR) applied only to flagged regions; a second OCR pass on low-confidence table cells.
- Optional LLM phrasing over the cited evidence, with the citation set held fixed and checked after generation.
- Postgres with row-level security, object storage, and a separate worker deployment that autoscales on oldest-waiting-age.
- Per-firm audit log of document access, and document deletion with index purge.
