"""OCR adapter around RapidOCR (PP-OCR detection + recognition models, ONNX on CPU).

Invoked only for pages/regions without a usable text layer (scans, photos, PNG/JPEG uploads).
Adds three things the raw engine does not give us:
  * page orientation detection (90/180/270 degree scans),
  * per-segment review signals: confidence, slant, pen-ink colour, overlaps,
  * "ink without recognised text" regions, so marks the engine skipped are flagged instead of lost.
"""
import math
import threading

import cv2
import numpy as np

from app import config
from app.errors import PermanentError

_local = threading.local()

ILLEGIBLE_BELOW = 0.60   # text withheld (not transcribed, not searchable), region flagged
REVIEW_BELOW = 0.85      # text kept, region flagged for review


class OCRUnavailable(RuntimeError):
    """Raised when the OCR engine cannot be loaded or crashes; the job layer treats it as transient."""


def _engine():
    eng = getattr(_local, "engine", None)
    if eng is None:
        try:
            from rapidocr import RapidOCR
            eng = RapidOCR(params={
                "Global.log_level": "error",
                "Global.text_score": 0.3,  # keep weak detections so they can be flagged, not silently dropped
                "Global.max_side_len": 2400,
                "EngineConfig.onnxruntime.intra_op_num_threads": 2,
            })
        except Exception as e:  # pragma: no cover - environment problem
            raise OCRUnavailable(f"OCR engine unavailable: {e}") from e
        _local.engine = eng
    return eng


def _run(img):
    if not config.OCR_ENABLED:  # permanent: retrying on the same host cannot help
        raise PermanentError("ocr_disabled", "This page needs OCR, which is turned off on this host (too little memory). "
                                             "Text-layer PDFs and the bundled samples work here.")
    try:
        r = _engine()(img)
    except OCRUnavailable:
        raise
    except Exception as e:
        raise OCRUnavailable(f"OCR engine failed: {e}") from e
    if r is None or r.boxes is None or r.txts is None:
        return []
    return [(np.asarray(b, dtype=float), str(t), float(s)) for b, t, s in zip(r.boxes, r.txts, r.scores)]


def _orientation_score(dets):
    return sum(s * len(t) for _, t, s in dets)


def _vertical_share(dets):
    tot = vert = 0.0
    for quad, text, _ in dets:
        if len(text) < 4:
            continue
        w = np.linalg.norm(quad[1] - quad[0])
        h = np.linalg.norm(quad[3] - quad[0])
        tot += len(text)
        if h > 1.5 * w:
            vert += len(text)
    return vert / tot if tot else 0.0


_ROT = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def rotate(img, deg):
    return img if deg == 0 else cv2.rotate(img, _ROT[deg])


def detect_rotation(img):
    """Clockwise rotation (0/90/180/270) that makes the page upright. Cheap: works on a thumbnail."""
    h, w = img.shape[:2]
    scale = min(1.0, 1100 / max(h, w))
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) if scale < 1 else img
    base = _run(small)
    candidates = [0]
    if _vertical_share(base) > 0.5:
        candidates = [90, 270]
    elif base and sum(s for _, _, s in base) / len(base) < 0.75:
        candidates = [0, 180]
    if candidates == [0]:
        return 0
    scored = {deg: _orientation_score(_run(rotate(small, deg))) for deg in candidates}
    return max(scored, key=scored.get)


def _ink_colour(img, x0, y0, x1, y1):
    """Classify the ink inside a box as 'pen' (saturated, typically blue) or 'print' (neutral)."""
    crop = img[max(0, y0):y1, max(0, x0):x1]
    if crop.size == 0:
        return "print", 0.0
    border = np.concatenate([crop[0], crop[-1], crop[:, 0], crop[:, -1]]).astype(float)
    bg = np.median(border, axis=0)
    px = crop.reshape(-1, 3).astype(float)
    dist = np.linalg.norm(px - bg, axis=1)
    ink = px[dist > 60]
    if len(ink) < 15:
        return "print", 0.0
    mean = ink.mean(axis=0)
    sat = float(mean.max() - mean.min())
    bluish = mean[2] > mean[0] + 25 and mean[2] > mean[1] + 10  # RGB order
    return ("pen" if sat > 45 and bluish else "print"), sat


def _angle(quad):
    dx, dy = quad[1] - quad[0]
    return math.degrees(math.atan2(dy, dx))


def ocr_page(img):
    """OCR an RGB uint8 image. Returns (rotation_applied, image_after_rotation, segments, marks).

    Segment coordinates are pixels in the rotated (upright) image.
    """
    deg = detect_rotation(img)
    img = rotate(img, deg)
    dets = _run(img)
    segs = []
    for quad, text, conf in dets:
        text = text.strip()
        if not text:
            continue
        x0, y0 = quad[:, 0].min(), quad[:, 1].min()
        x1, y1 = quad[:, 0].max(), quad[:, 1].max()
        ink, sat = _ink_colour(img, int(x0), int(y0), int(x1), int(y1))
        segs.append({"text": text, "bbox": [float(x0), float(y0), float(x1), float(y1)],
                     "qw": float(np.linalg.norm(quad[1] - quad[0])), "qh": float(np.linalg.norm(quad[3] - quad[0])),
                     "conf": round(conf, 3), "angle": round(_angle(quad), 2), "ink": ink, "src": "ocr"})
    marks = unrecognised_ink(img, [s["bbox"] for s in segs])
    return deg, img, segs, marks


def unrecognised_ink(img, boxes):
    """Regions that contain pen/print strokes but no recognised text (struck-out marks, scribbles,
    handwriting the detector skipped). Solid fills, rules and page edges are ignored."""
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
    h, w = gray.shape
    ink = (gray < 150).astype(np.uint8)
    # remove long horizontal / vertical rules (table borders, underlines of printed forms)
    for k in ((max(25, w // 25), 1), (1, max(25, h // 25))):
        lines = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, k))
        ink[lines > 0] = 0
    pad = 6
    for x0, y0, x1, y1 in boxes:
        ink[max(0, int(y0) - pad):int(y1) + pad, max(0, int(x0) - pad):int(x1) + pad] = 0
    dil = cv2.dilate(ink, np.ones((9, 9), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(dil, 8)
    page_area = h * w
    out = []
    for i in range(1, n):
        x, y, bw, bh, _ = stats[i]
        area = bw * bh
        if area < page_area * 0.0006 or area > page_area * 0.06:
            continue
        margin = 0.02
        if x < w * margin or y < h * margin or x + bw > w * (1 - margin) or y + bh > h * (1 - margin):
            continue
        density = ink[y:y + bh, x:x + bw].mean()
        if density < 0.015 or density > 0.45:  # too faint, or a solid fill/logo block
            continue
        out.append([float(x), float(y), float(x + bw), float(y + bh)])
    return out
