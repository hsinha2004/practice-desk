"""Document -> page-by-page extraction with provenance.

Routing per page (the same layout engine runs after every route):
  text_layer : the PDF has a usable text layer -> word boxes straight from the PDF (fast, exact).
  ocr        : scanned/photographed page or PNG/JPEG -> render at PD_OCR_DPI, detect orientation, OCR.
  mixed      : text layer plus embedded images covering part of the page -> text layer + OCR of the
               image regions only (OCR boxes overlapping text-layer words are dropped).
All coordinates are reported in page units: PDF points for PDF pages, pixels for image uploads.
"""
import io
import math
import re
import time
import warnings

import numpy as np

from app import config
from app.errors import PermanentError, TransientError
from app.extract import layout, ocr
from app.extract.fields import analyse_document

warnings.filterwarnings("ignore")


def _pymupdf():
    import pymupdf
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    return pymupdf


def _text_quality(text):
    t = text.strip()
    if len(t) < 20:
        return 0.0
    bad = t.count("�") + sum(1 for c in t if ord(c) < 32 and c not in "\n\t\r")
    alnum = sum(c.isalnum() for c in t)
    return 0.0 if bad > len(t) * 0.05 else alnum / len(t)


# Text drawn in a handwriting-style font is a typed stand-in for a handwritten note (a digital "sticky note").
HAND_FONT = re.compile(r"caveat|handwrit|hand\b|script|brush|marker|comic|kalam|indie ?flower|shadows|homemade|dancing|pacifico|cursive", re.I)


def _font_flags(page, segs, page_no):
    flags = []
    for b in page.get_text("dict")["blocks"]:
        for ln in b.get("lines", []):
            for sp in ln["spans"]:
                if not sp["text"].strip() or not HAND_FONT.search(sp["font"]):
                    continue
                for s in segs:
                    if not s.get("flag") and _overlap_ratio(s["bbox"], list(sp["bbox"])) > 0.5:
                        s["flag"] = "handwritten"
                        flags.append({"type": "handwritten", "page": page_no, "bbox": s["bbox"], "seg_id": s["id"], "text": s["text"],
                                      "ocr_guess": None, "confidence": 1.0,
                                      "reasons": [f"set in a handwriting-style font ({sp['font']}): treated as a handwritten annotation"]})
    return flags


def _text_layer_segments(page, page_no):
    """Words -> segments: words on the same PDF line are joined unless separated by a column-sized gap."""
    words = page.get_text("words", sort=False)
    lines = {}
    for x0, y0, x1, y1, w, b, l, n in words:
        lines.setdefault((b, l), []).append((x0, y0, x1, y1, w))
    segs = []
    for key in sorted(lines):
        ws = sorted(lines[key], key=lambda w: w[0])
        cur = [ws[0]]
        for w in ws[1:]:
            h = max(w[3] - w[1], 1.0)
            if w[0] - cur[-1][2] > max(4.0, 0.9 * h):
                segs.append(cur)
                cur = [w]
            else:
                cur.append(w)
        segs.append(cur)
    out = []
    for k, ws in enumerate(segs):
        out.append({"id": f"p{page_no}-s{k + 1}", "text": " ".join(w[4] for w in ws),
                    "bbox": [min(w[0] for w in ws), min(w[1] for w in ws), max(w[2] for w in ws), max(w[3] for w in ws)],
                    "conf": 1.0, "src": "text_layer"})
    return out


def _overlap_ratio(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    area = max(1e-6, min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])))
    return ix * iy / area


def _ocr_segments(img, scale, offset, page_no, start):
    """OCR an image and map results into page units. Returns (rotation, segments, flags)."""
    deg, upright, segs, marks = ocr.ocr_page(img)
    ox, oy = offset
    flags, out = [], []

    def tr(b):
        return [round(ox + b[0] * scale, 2), round(oy + b[1] * scale, 2), round(ox + b[2] * scale, 2), round(oy + b[3] * scale, 2)]

    angles = [s["angle"] for s in segs if len(s["text"]) >= 8]
    base_angle = float(np.median(angles)) if angles else 0.0
    th = math.radians(base_angle)
    ih, iw = upright.shape[:2]
    pcx, pcy = iw / 2, ih / 2
    for k, s in enumerate(segs):
        sid = f"p{page_no}-s{start + k + 1}"
        seg = {"id": sid, "text": s["text"], "bbox": tr(s["bbox"]), "conf": s["conf"], "src": "ocr", "ink": s["ink"]}
        # layout box: centre rotated by -skew, true (unskewed) width/height; used for row/column grouping only
        cx, cy = (s["bbox"][0] + s["bbox"][2]) / 2 - pcx, (s["bbox"][1] + s["bbox"][3]) / 2 - pcy
        dx, dy = cx * math.cos(th) + cy * math.sin(th) + pcx, -cx * math.sin(th) + cy * math.cos(th) + pcy
        seg["lbox"] = tr([dx - s["qw"] / 2, dy - s["qh"] / 2, dx + s["qw"] / 2, dy + s["qh"] / 2])
        reasons = []
        if s["conf"] < ocr.ILLEGIBLE_BELOW:
            seg["ocr_guess"] = s["text"]
            seg["text"] = "[illegible]"
            reasons.append(f"OCR confidence {s['conf']:.2f} is below {ocr.ILLEGIBLE_BELOW}: text withheld, not guessed")
            kind = "illegible"
        elif s["conf"] < ocr.REVIEW_BELOW:
            reasons.append(f"OCR confidence {s['conf']:.2f} is below {ocr.REVIEW_BELOW}")
            kind = "low_confidence"
        else:
            kind = None
        if s["ink"] == "pen":
            reasons.append("pen-coloured ink: handwritten annotation")
            kind = kind or "handwritten"
        if abs(s["angle"] - base_angle) > 2.5 and len(s["text"]) >= 6:
            reasons.append(f"text slanted {s['angle'] - base_angle:+.1f}° from the page baseline")
            kind = kind or "handwritten"
        if kind:
            seg["flag"] = kind
            flags.append({"type": kind, "page": page_no, "bbox": seg["bbox"], "seg_id": sid,
                          "text": None if kind == "illegible" else s["text"], "ocr_guess": seg.get("ocr_guess"),
                          "confidence": s["conf"], "reasons": reasons})
        out.append(seg)
    for i, a in enumerate(out):
        for b in out[i + 1:]:
            if _overlap_ratio(a["bbox"], b["bbox"]) > 0.3:
                flags.append({"type": "overlapping_text", "page": page_no, "bbox": layout.union([a["bbox"], b["bbox"]]),
                              "text": f'{a["text"]} / {b["text"]}', "confidence": min(a["conf"], b["conf"]),
                              "reasons": ["two text regions overlap (e.g. a note written over print); verify against the original"]})
    for m in marks:
        flags.append({"type": "unrecognised_mark", "page": page_no, "bbox": tr(m), "text": None, "confidence": None,
                      "reasons": ["ink present but no text recognised (scribble, struck-out or overlapping writing); not transcribed"]})
    return deg, out, flags


def _load_image(data):
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = config.MAX_IMAGE_PIXELS
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = ImageOps.exif_transpose(im).convert("RGB")
    except Image.DecompressionBombError:
        raise PermanentError("image_too_large", f"Image exceeds {config.MAX_IMAGE_PIXELS:,} pixels")
    except Exception as e:
        raise PermanentError("unreadable_image", f"Image could not be decoded: {type(e).__name__}")
    if min(im.size) < 50:
        raise PermanentError("image_too_small", "Image is smaller than 50 px on one side")
    return np.asarray(im)


def open_pdf(data):
    pymupdf = _pymupdf()
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        raise PermanentError("unreadable_pdf", "The PDF is damaged or truncated and cannot be opened")
    if doc.needs_pass:
        raise PermanentError("encrypted_pdf", "Password-protected PDFs are not supported")
    if doc.page_count == 0:
        raise PermanentError("empty_pdf", "The PDF has no pages")
    if doc.page_count > config.MAX_PAGES:
        raise PermanentError("too_many_pages", f"{doc.page_count} pages exceeds the {config.MAX_PAGES}-page limit")
    return doc


def extract(data, mime, progress=lambda done, total: None):
    """Full extraction. Raises PermanentError / TransientError."""
    started = time.time()
    pages = []
    if mime == "application/pdf":
        doc = open_pdf(data)
        total = doc.page_count
        for i in range(total):
            try:
                page = doc[i]
                pages.append(_extract_pdf_page(page, i + 1))
            except (PermanentError, TransientError, ocr.OCRUnavailable):
                raise
            except Exception as e:
                raise PermanentError("unreadable_page", f"Page {i + 1} could not be parsed: {type(e).__name__}")
            progress(i + 1, total)
            if time.time() - started > config.OCR_DOC_BUDGET_SECONDS:
                raise TransientError("time_budget", "Document exceeded the processing time budget")
    else:
        img = _load_image(data)
        h, w = img.shape[:2]
        deg, segs, flags = _ocr_segments(img, 1.0, (0, 0), 1, 0)
        if deg in (90, 270):
            w, h = h, w
        pages.append(_finish_page(1, w, h, "ocr", segs, flags, rotation=deg))
        progress(1, 1)
    result = {"pipeline_version": config.PIPELINE_VERSION, "page_count": len(pages), "pages": pages}
    result.update(analyse_document(pages))
    result["timing_seconds"] = round(time.time() - started, 2)
    return result


def _extract_pdf_page(page, page_no):
    w, h = page.rect.width, page.rect.height
    text = page.get_text()
    quality = _text_quality(text)
    img_infos = [ii for ii in page.get_image_info() if ii.get("bbox")]
    img_cover = sum((b[2] - b[0]) * (b[3] - b[1]) for b in (ii["bbox"] for ii in img_infos)) / (w * h)
    if quality >= 0.3:
        segs = _text_layer_segments(page, page_no)
        flags = _font_flags(page, segs, page_no)
        route = "text_layer"
        big = [ii["bbox"] for ii in img_infos if (ii["bbox"][2] - ii["bbox"][0]) * (ii["bbox"][3] - ii["bbox"][1]) > 0.08 * w * h]
        if big:
            route = "mixed"
            pymupdf = _pymupdf()
            for bb in big:
                clip = pymupdf.Rect(bb) & page.rect
                pix = page.get_pixmap(dpi=config.OCR_DPI, clip=clip)
                img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]
                _, osegs, oflags = _ocr_segments(img, 72 / config.OCR_DPI, (clip.x0, clip.y0), page_no, len(segs))
                keep = [s for s in osegs if not any(_overlap_ratio(s["bbox"], t["bbox"]) > 0.3 for t in segs)]
                segs += keep
                flags += oflags
        return _finish_page(page_no, w, h, route, segs, flags)
    pix = page.get_pixmap(dpi=config.OCR_DPI)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]
    deg, segs, flags = _ocr_segments(np.ascontiguousarray(img), 72 / config.OCR_DPI, (0, 0), page_no, 0)
    if deg in (90, 270):
        w, h = h, w
    route = "ocr" if img_cover > 0.5 or not quality else "ocr_fallback"
    return _finish_page(page_no, w, h, route, segs, flags, rotation=deg)


def _restore_boxes(lay, by_id):
    """Layout ran on deskewed boxes; report citations with the true page boxes."""
    def u(ids):
        bs = [by_id[i]["bbox"] for i in ids if i in by_id]
        return layout.union(bs) if bs else None

    for b in lay["blocks"]:
        if b["type"] == "text":
            for ln in b["lines"]:
                ln["bbox"] = u(ln["seg_ids"]) or ln["bbox"]
            b["bbox"] = layout.union(l["bbox"] for l in b["lines"])
        else:
            for h in b["header"]:
                h["bbox"] = u(h["seg_ids"]) or h["bbox"]
            for r in b["rows"]:
                for c in r["cells"]:
                    if c["seg_ids"]:
                        c["bbox"] = u(c["seg_ids"])
                r["bbox"] = layout.union(c["bbox"] for c in r["cells"] if c["bbox"])
            b["bbox"] = layout.union([h["bbox"] for h in b["header"]] + [r["bbox"] for r in b["rows"]])
    for r in lay["rows"]:
        r["bbox"] = u(r["seg_ids"]) or r["bbox"]


def _finish_page(page_no, w, h, route, segs, flags, rotation=0):
    work = [{**s, "bbox": s["lbox"]} if "lbox" in s else s for s in segs]
    lay = layout.analyse(work, page_no)
    _restore_boxes(lay, {s["id"]: s for s in segs})
    for s in segs:
        s.pop("lbox", None)
    confs = [s["conf"] for s in segs if s.get("src") == "ocr"]
    return {
        "page": page_no, "width": round(w, 2), "height": round(h, 2), "route": route, "rotation_applied": rotation,
        "ocr_mean_confidence": round(float(np.mean(confs)), 3) if confs else None,
        "segments": segs, "blocks": lay["blocks"], "rows": lay["rows"],
        "transcription": layout.transcription(lay["blocks"]),
        "flags": flags,
    }
