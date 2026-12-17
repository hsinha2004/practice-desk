# Citations, retrieval, answering and reuse

## 1. Citation mapping

Every citation is `{document_id, page (1-based), bbox [x0,y0,x1,y1], text}`. Here is how each level maps back to the source:

```
segment  (PDF word run or OCR line: text, bbox, conf, id p3-s12)
  └─ line / table cell        (layout: rows clustered by centre line; cells assigned to header columns)
       └─ block / table row   (XY-cut reading order; ids p3-b2-l1, p3-t1-r4)
            ├─ field evidence  {page, bbox, text, ref = line or row id}        → extraction JSON
            └─ chunk sentence  {text, bbox (union of its lines), boiler flag} → search index
```

- **Text-layer pages:** boxes are PDF word boxes in points, so they are exact.
- **OCR pages:** boxes are the OCR quads' axis-aligned bounds. For layout, a deskewed copy of each box (rotated by the median text angle) is
  used to group rows and columns. The **true** box is then restored for citations, so a highlight sits on the ink even on a tilted scan.
- **Rotated uploads** (90/180/270°, detected from text-box orientation and confidence) are OCR'd upright. `rotation_applied` is recorded, and
  `/pages/{n}.png` serves the page in the same upright frame, so coordinates match the image the reviewer sees.
- **Mixed pages** (a digital page with an embedded scan) use text-layer words plus OCR of each image region larger than 8% of the page.
  Image-pixel coordinates are mapped into page points, and OCR text that overlaps existing text-layer words is dropped.
- **In the UI** a citation is the link `#/w/{ws}/doc/{doc}?page=N&hl=x0,y0,x1,y1`. The viewer draws the box as a percentage of the page size
  (resolution-independent) and scrolls to it. The link goes through the same access check as every API call.

## 2. Chunking (what is indexed)

| Chunk kind | Built from | Why |
|---|---|---|
| `clause` | A numbered heading (`13.2 Operative requirement`) and its lines, with its section (`13 Temperature-controlled shipments`) | Lets a clause buried mid-agreement be retrieved on its own, with its heading as a high-weight field |
| `block` | Un-numbered paragraphs, under the current section or document title | Notices, memos, letters |
| `table_row` | One row as `Header: cell; Header: cell`, with the table header as its heading | Row-level answers ("Qty: 47; Decision: accepted") keep their column relationships |
| `field` | Generated summaries of parties (role, name, alias, GSTIN), the invoice summary, and reconciliation | Search can hit structured data; each one is cited to the source line |
| `annotation` | Legible handwritten or flagged notes | Handwriting is searchable and labelled as such; withheld (illegible) text is never indexed |

**Boilerplate suppression.** A sentence that appears in three or more chunks of a document (the repeated `x.1`, `x.3`, `x.4` and `x.5` text in the 24-section agreement) is
marked `boiler`. It moves to the low-weight `boiler` FTS column and is never chosen as an answer sentence. This stops near-identical early
sections from outranking the one clause that differs.

**Cross-references.** A sentence that points at another section ("This specific rule overrides the standard shipment deadline in Section 01")
is indexed in the same low-weight column. It describes the *other* section, so "the deadline for a standard shipment" must find Section 01 or 11,
not the clause that overrides it. The sentence is still quoted when its clause is the answer.

**Form fields.** A `Label: value` line ("Delay: 2 hours 45 minutes against scheduled receipt") is its own sentence, so it is quoted and boxed alone.

**Invoice summary.** Besides the header fields and reconciliation, it lists the distinct goods on the bill ("Goods: Mild-steel flats …"), so
"the steel invoice" finds the bill whose rows are steel, and it states each mismatch ("computed 232,036.00, printed …, difference +75.00").

## 3. Retrieval and re-ranking

1. **Concepts.** The question is tokenised (stop words removed), singularised and expanded with a small accounting synonym map
   (`deadline → within / interval / limit / due`, `claim → remedy / request`, `delay → delayed / late`, `temperature → cold / chilled / refrigerated`, `supplier → seller / vendor / billed`, …).
   Generic words are marked weak.
2. **Candidates.** One FTS5 `MATCH` with all concept alternatives OR-ed, using `bm25(chunks_fts, 3.0, 1.0, 0.1)` (heading, body, boiler). It is limited to 80 rows and
   filtered by `workspace_id`, `firm_id`, `documents.status='ready'` and the optional `document_id`.
3. **Re-rank** each candidate:
   `0.20·bm25_norm + 0.15·bm25_literal_norm + 0.40·concept_coverage + 0.08·phrase_bigrams + 0.15·intent_match + 0.12·field_label + 0.10·named_doc_type − 0.25·empty`.
   `bm25_literal` scores only the question's own words, so a clause that says "a claim is received" beats one that matches only the synonyms
   "remedy request". An intent match is a duration for deadline or "how long" questions, a GSTIN pattern for GSTIN questions, an amount for money
   questions, or a date for "when did / effective from" questions. `field_label` is a `Label: value` line whose label names the asked thing and
   whose value has the asked shape ("Delay: 2 hours 45 minutes" for "how long was it delayed").
4. **Answer sentence.** Inside the best passage, pick the non-boilerplate sentence covering the most concepts, with intent signals as the tie-break.
   A form-field answer also quotes up to two more fields of the same form that carry question words the first lacks ("Carrier: Bluefen Logistics").
   A list question ("which records are pending?") answered from a table row returns every row of that table that holds the most selective
   question word the row matched, each cited. A money question answered from an invoice summary, with no document named, notes the other
   invoices that match about as well.
5. **Context.** Each evidence item carries its section heading and the neighbouring chunk before and after it (the "parent and surrounding context").
   Only the top passages (at most 8 evidence items) are returned, never the whole document.

## 4. Answer composition

Questions are split into parts ("…? What GSTIN is listed for the timber supplier?"). Each part is classified:

| Intent | Answered from | Rules |
|---|---|---|
| `supplier` ("who supplied our steel") | `facts`: invoices whose **line items** mostly (≥ 50%) match the goods. The match uses description words plus HSN chapter (steel → 72/73, timber → 44, footwear → 64) | Answer = the **seller** party on those bills. Credit notes are reported as returns, never as supply. If the bill names a different manufacturer, a note says so. |
| `manufacturer` | `Manufacturer:` on the bill, or a GST registration | Never substitutes the seller. If no manufacturer is named, the answer says so. |
| `gstin_role` ("GSTIN of the timber supplier / the manufacturer") | That party's GSTIN on the bill, or a GST **registration** whose registrant (or trade-name alias) is the same entity | **Never** borrows another party's GSTIN. If none is printed: "Not found in the indexed documents" plus the reason, and a note that the other party's GSTIN was not reused. |
| `gstin_entity` ("GSTIN of Arcbeam Rolling Works") | Registrations, seller and bill-to blocks matching the name or alias; failing those, table rows (a register's Counterparty and GSTIN columns) that name the party | Several different values for one entity are listed, none chosen (`partial`). A value in a GSTIN field that is not a valid GSTIN is shown as printed, marked invalid (`partial`). |
| `passage` | Clause retrieval (§3) | See abstention and conflicts below |

**Abstention.** If the best passage's coverage of the strong (non-generic) concepts is below **0.6** (or 0.5 when there are fewer than 3 strong
concepts), or there is no candidate at all, the part answers `Not found in the indexed documents.` with the concepts no document mentions, and no citations.
Evidence is still shown as "closest passages", marked insufficient.

**Conflicts and amendments.** For deadline-type answers, other passages that state a different period in a deadline context are listed with the value,
page and heading. A passage the answer explicitly overrides ("overrides the standard deadline in Section 01") is labelled `overridden`; the others
are `different_value`. Credit notes are linked to their original invoice. When a question names two document types ("does the notice
state …, or does the agreement …"), each document's own position is reported separately (for example, the notice "does not change or state the filing deadline").

## 5. Reuse cache ("repeatable piece of work")

| Aspect | Design |
|---|---|
| What is reused | The composed answer (parts, citations, evidence) for a question in a workspace |
| Key | `sha256(json([firm_id, workspace_id, normalise(question), document_id or "*", workspace.index_version, PIPELINE_VERSION, ANSWER_VERSION]))`. `normalise` lowercases, collapses whitespace and trims trailing `?.!` |
| Scope | Firm and workspace are part of the key, and every lookup also filters `workspace_id`. Entries are never shared across clients or firms. |
| TTL | `PD_CACHE_TTL_SECONDS = 900` (15 min); older entries are ignored and overwritten |
| Size | `PD_CACHE_MAX_ENTRIES = 2000` across the deployment, evicted by least recent use (`last_hit_at`) |
| Invalidation | **Index update:** the publish transaction bumps `index_version` and deletes the workspace's entries. **Filter change:** `document_id` is in the key. **Model or pipeline change:** both version strings are in the key, so a deploy that changes extraction or answering never serves old answers. |
| Reuse vs fresh | The response's `cache` block has `hit`, a short `key`, `index_version`, `age_seconds` and `hits`. The UI shows "Reused answer: key …, index v7, 12s old, hit 3" or "Fresh computation: key …". |
| Never cached | The `scope` note (how many documents are ready, processing or failed) is computed on every request, so a cached answer still reports current processing status honestly. |

Evaluation checks C1 and C2 cover reuse and workspace scoping; B2 covers invalidation on index update. Tests in `tests/test_answers.py` also cover
normalisation, cross-workspace isolation, index-version invalidation and model-version invalidation.
