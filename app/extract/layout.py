"""Layout analysis shared by text-layer pages and OCR pages.

Input: "segments" — short runs of text with a bounding box (a PDF line fragment or an OCR line).
Output: a page layout in reading order:
  * tables  — a header row plus body rows whose cells are assigned to header columns by x position,
              so header/row/total relationships survive (dense registers, invoice line items, logs);
  * blocks  — remaining text grouped by recursive XY-cut, so side-by-side boxes (supplier | reference)
              are read box by box instead of interleaved line by line.
"""
import re
import statistics

_NUMERIC = re.compile(r"^[\s(₹$€£-]*(?:INR|Rs\.?|USD|EUR)?\s*-?[\d,]+(?:\.\d+)?\)?\s*%?$", re.I)
_LABEL_VALUE = re.compile(r"^[^:]{2,40}:\s*\S")


def is_numeric(text):
    return bool(_NUMERIC.match(text.strip()))


def _h(s):
    return s["bbox"][3] - s["bbox"][1]


def _cy(s):
    return (s["bbox"][1] + s["bbox"][3]) / 2


def union(bboxes):
    bboxes = list(bboxes)
    return [min(b[0] for b in bboxes), min(b[1] for b in bboxes), max(b[2] for b in bboxes), max(b[3] for b in bboxes)]


def build_rows(segs):
    """Cluster segments into visual rows: a segment joins the row whose centre line is closest,
    if within half a line height. Comparing centre lines (not growing union boxes) keeps
    slightly skewed scans from snowballing several rows into one."""
    rows = []
    for s in sorted(segs, key=lambda s: (_cy(s), s["bbox"][0])):
        cy, h = _cy(s), _h(s)
        best, bestd = None, None
        for r in rows[-6:]:
            d = abs(r["cy"] - cy)
            if d <= 0.5 * min(h, r["h"]) + 1 and (bestd is None or d < bestd):
                best, bestd = r, d
        if best is None:
            rows.append({"segs": [s], "bbox": list(s["bbox"]), "cy": cy, "h": h})
        else:
            best["segs"].append(s)
            best["bbox"] = union([best["bbox"], s["bbox"]])
            best["cy"] = statistics.median(_cy(x) for x in best["segs"])
            best["h"] = statistics.median(_h(x) for x in best["segs"])
    for r in rows:
        r["segs"].sort(key=lambda s: s["bbox"][0])
    rows.sort(key=lambda r: r["cy"])
    return rows


def _header_candidate(row):
    segs = row["segs"]
    if len(segs) < 3:
        return False
    for s in segs:
        t = s["text"].strip()
        if len(t) > 32 or len(t.split()) > 4 or _LABEL_VALUE.match(t) or is_numeric(t):
            return False
    return sum(bool(re.search(r"\d", s["text"])) for s in segs) <= 1


def _columns(header):
    xs = [s["bbox"] for s in header["segs"]]
    cols = []
    for i, b in enumerate(xs):
        left = -1e9 if i == 0 else (xs[i - 1][2] + b[0]) / 2
        right = 1e9 if i == len(xs) - 1 else (b[2] + xs[i + 1][0]) / 2
        cols.append((left, right))
    return cols


def _assign(seg, cols):
    """Column index for a segment, or None if it spans several columns (a sentence under a table)."""
    x0, _, x1, _ = seg["bbox"]
    overlaps = [max(0.0, min(x1, r) - max(x0, l)) for l, r in cols]
    width = max(x1 - x0, 1e-6)
    spanned = sum(1 for o in overlaps if o > 0.25 * width)
    if spanned >= 3 or (spanned == 2 and width > 220):
        return None
    cx = (x0 + x1) / 2
    for i, (l, r) in enumerate(cols):
        if l <= cx < r:
            return i
    return max(range(len(cols)), key=lambda i: overlaps[i])


def _row_fits(row, cols):
    idx = [_assign(s, cols) for s in row["segs"]]
    if any(i is None for i in idx):
        return None
    return idx


def find_tables(rows, med_h):
    """Header-anchored table detection. Returns (tables, set_of_row_indexes_used)."""
    tables, used = [], set()
    i = 0
    while i < len(rows):
        row = rows[i]
        if i in used or not _header_candidate(row):
            i += 1
            continue
        cols = _columns(row)
        body, last_top, pitches = [], row["bbox"][1], []
        j = i + 1
        while j < len(rows):
            r = rows[j]
            step = r["bbox"][1] - last_top  # top-to-top distance
            limit = 1.7 * statistics.median(pitches) if len(pitches) >= 2 else 4.0 * med_h
            if step > limit:
                break
            idx = _row_fits(r, cols)
            if idx is None:
                break
            if len(set(idx)) < 2 and len(body) == 0:
                break
            pitches.append(step)
            body.append((r, idx))
            last_top = r["bbox"][1]
            j += 1
        if len(body) >= 2:
            tables.append(_make_table(row, cols, body))
            used.update(range(i, j))
            i = j
        else:
            i += 1
    return tables, used


def _make_table(header, cols, body):
    hdr = [{"text": s["text"].strip(), "bbox": s["bbox"], "seg_ids": [s["id"]]} for s in header["segs"]]
    rows = []
    for r, idx in body:
        cells = [[] for _ in cols]
        for s, k in zip(r["segs"], idx):
            cells[k].append(s)
        out = []
        for c in cells:
            if c:
                out.append({"text": " ".join(s["text"].strip() for s in c), "bbox": union(s["bbox"] for s in c),
                            "conf": min(s.get("conf", 1.0) for s in c), "seg_ids": [s["id"] for s in c]})
            else:
                out.append({"text": "", "bbox": None, "conf": None, "seg_ids": []})
        rows.append({"cells": out, "bbox": r["bbox"]})
    bbox = union([header["bbox"]] + [r["bbox"] for r, _ in body])
    return {"type": "table", "header": hdr, "rows": rows, "bbox": bbox}


def _merge_label_amounts(rows):
    """Glue 'Net taxable value .......... 95,260.00' pairs so XY-cut never separates a label from its amount."""
    out = []
    for r in rows:
        segs = r["segs"]
        merged = []
        for s in segs:
            if merged and is_numeric(s["text"]) and not is_numeric(merged[-1]["text"]) \
                    and not _LABEL_VALUE.match(merged[-1]["text"]) and len(merged[-1]["text"]) < 60:
                p = merged[-1]
                merged[-1] = {**p, "text": f'{p["text"]}  {s["text"]}', "bbox": union([p["bbox"], s["bbox"]]),
                              "conf": min(p.get("conf", 1), s.get("conf", 1)),
                              "parts": p.get("parts", [p["id"]]) + [s["id"]]}
            else:
                merged.append(s)
        out.extend(merged)
    return out


def _widest_gap(items, axis):
    """(gap, first_group, second_group) for the widest whitespace gap along an axis."""
    a0, a1 = (0, 2) if axis == "x" else (1, 3)
    items = sorted(items, key=lambda it: it["bbox"][a0])
    best, end = (0.0, None), items[0]["bbox"][a1]
    for k, it in enumerate(items[1:], start=1):
        gap = it["bbox"][a0] - end
        if gap > best[0]:
            best = (gap, k)
        end = max(end, it["bbox"][a1])
    if best[1] is None:
        return 0.0, None, None
    return best[0], items[:best[1]], items[best[1]:]


def xy_cut(items, med_h, depth=0):
    """Recursive XY-cut that always cuts the widest gap first (relative to its axis threshold).
    A wide column gutter therefore wins over the small gap under a box heading, so side-by-side
    boxes are read heading+content, box by box."""
    if len(items) <= 1 or depth > 60:
        return [items]
    gy, ya, yb = _widest_gap(items, "y")
    gx, xa, xb = _widest_gap(items, "x")
    ny, nx = gy / (1.5 * med_h), gx / (1.8 * med_h)
    if max(ny, nx) < 1:
        return [items]
    a, b = (ya, yb) if ny >= nx else (xa, xb)
    return xy_cut(a, med_h, depth + 1) + xy_cut(b, med_h, depth + 1)


def analyse(segs, page_no):
    """Turn segments into an ordered page layout. Segments must have unique 'id'."""
    if not segs:
        return {"blocks": [], "rows": []}
    med_h = statistics.median(_h(s) for s in segs) or 10.0
    rows = build_rows(segs)
    tables, used = find_tables(rows, med_h)
    loose_rows = [r for k, r in enumerate(rows) if k not in used]
    items = _merge_label_amounts(loose_rows) + tables
    blocks = []
    for n, leaf in enumerate(xy_cut(items, med_h)):
        tbls = [it for it in leaf if it.get("type") == "table"]
        texts = [it for it in leaf if it.get("type") != "table"]
        for t in tbls:
            t["id"] = f"p{page_no}-t{len(blocks) + 1}"
            for k, r in enumerate(t["rows"]):
                r["id"] = f'{t["id"]}-r{k + 1}'
            blocks.append(t)
        if texts:
            lines = []
            for r in build_rows(texts):
                lines.append({"text": "  ".join(s["text"].strip() for s in r["segs"]), "bbox": r["bbox"],
                              "conf": min(s.get("conf", 1.0) for s in r["segs"]),
                              "seg_ids": [p for s in r["segs"] for p in s.get("parts", [s["id"]])]})
            bid = f"p{page_no}-b{len(blocks) + 1}"
            for k, ln in enumerate(lines):
                ln["id"] = f"{bid}-l{k + 1}"
            blocks.append({"type": "text", "id": bid, "bbox": union(l["bbox"] for l in lines), "lines": lines})
    # page-wide visual rows (label .... value pairs across the full width) for field parsing
    page_rows = [{"text": "  ".join(s["text"].strip() for s in r["segs"]), "bbox": r["bbox"],
                  "seg_ids": [s["id"] for s in r["segs"]]} for r in rows]
    return {"blocks": blocks, "rows": page_rows}


def transcription(blocks):
    out = []
    for b in blocks:
        if b["type"] == "table":
            out.append(" | ".join(h["text"] for h in b["header"]))
            out.append(" | ".join("---" for _ in b["header"]))
            for r in b["rows"]:
                out.append(" | ".join(c["text"] for c in r["cells"]))
        else:
            out.extend(l["text"] for l in b["lines"])
        out.append("")
    return "\n".join(out).strip()
