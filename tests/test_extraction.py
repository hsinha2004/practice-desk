"""Extraction output validation: fields, citations, missing vs zero, mismatches reported (never corrected)."""
import pytest

from app.errors import PermanentError
from app.extract.fields import _flag_odd_codes
from app.extract.pipeline import extract
from tests.conftest import FIX, make_pdf

SYNTHETIC = [(50, 60, "TAX INVOICE"), (50, 90, "Invoice No: SYN-001"), (50, 105, "Date: 03/12/2026"), (50, 120, "Currency: INR"),
             (50, 160, "SELLER"), (50, 175, "Acme Fasteners"), (300, 160, "BILL TO"), (300, 175, "Juniper Transit"),
             (50, 220, "Description"), (300, 220, "Qty"), (370, 220, "Unit price"), (480, 220, "Amount"),
             (50, 240, "Hex bolts M8"), (300, 240, "10"), (370, 240, "2.00"), (480, 240, "20.00"),
             (50, 256, "Washers"), (370, 256, "1.50"), (480, 256, "15.00"),                       # quantity cell left blank
             (50, 272, "Sample spacer"), (300, 272, "0"), (370, 272, "4.00"), (480, 272, "0.00"),  # a real zero
             (370, 310, "Subtotal"), (480, 310, "35.00"), (370, 326, "Total"), (480, 326, "36.00")]  # printed total is off by 1.00


@pytest.fixture(scope="module")
def text_invoice():
    return extract((FIX / "04_OCR_And_Recovery" / "01_text_invoice.pdf").read_bytes(), "application/pdf")


@pytest.fixture(scope="module")
def scanned_invoice():
    return extract((FIX / "04_OCR_And_Recovery" / "03_scanned_invoice.png").read_bytes(), "image/png")


def _assert_cited(ev, ex):
    assert ev and 1 <= ev["page"] <= ex["page_count"]
    x0, y0, x1, y1 = ev["bbox"]
    p = ex["pages"][ev["page"] - 1]
    assert 0 <= x0 < x1 <= p["width"] + 1 and 0 <= y0 < y1 <= p["height"] + 1
    assert ev.get("text")


def test_text_invoice_fields_and_citations(text_invoice):
    ex = text_invoice
    inv = ex["invoice"]
    assert ex["doc_type"] == "invoice" and ex["pages"][0]["route"] == "text_layer"
    assert inv["vendor"]["value"] == "Northbay Supplies" and inv["invoice_number"]["value"] == "JT-2026-014"
    assert [(i["description"], i["quantity"], i["unit_price"], i["amount"]) for i in inv["line_items"]] == [
        ("Dock labels", 3.0, 1240.0, 3720.0), ("Cable trays", 7.0, 850.0, 5950.0), ("Safety tags", 6.0, 320.0, 1920.0)]
    assert inv["subtotal"]["value"] == 11590.0 and inv["total"]["value"] == 11890.0
    assert inv["reconciliation"]["status"] == "reconciled"
    for k in ("invoice_number", "date", "currency", "vendor", "total", "subtotal"):
        assert inv[k]["status"] == "found"
        _assert_cited(inv[k]["evidence"], ex)
    for it in inv["line_items"]:
        assert it["page"] == 1 and len(it["bbox"]) == 4


def test_every_segment_has_page_and_box(text_invoice, scanned_invoice):
    for ex in (text_invoice, scanned_invoice):
        for p in ex["pages"]:
            assert p["page"] >= 1
            for s in p["segments"]:
                x0, y0, x1, y1 = s["bbox"]
                assert x0 <= x1 and y0 <= y1 and x1 <= p["width"] + 1 and y1 <= p["height"] + 1


def test_scanned_invoice_reports_printed_total_mismatch(scanned_invoice):
    ex = scanned_invoice
    inv = ex["invoice"]
    assert ex["pages"][0]["route"] == "ocr"
    assert inv["invoice_number"]["value"] == "QP-2026-031"
    assert sum(i["amount"] for i in inv["line_items"]) == pytest.approx(3240.0)
    assert inv["total"]["value"] == 3250.0  # printed value kept as printed, not corrected
    assert inv["reconciliation"]["status"] == "mismatch"
    assert any("mismatch" in w["type"] or "does not" in w["message"] for w in ex["warnings"])
    assert ex["review_flags"], "handwritten / unreadable regions must be flagged for review"


def test_missing_is_not_zero_and_mismatch_is_reported():
    ex = extract(make_pdf(SYNTHETIC), "application/pdf")
    items = ex["invoice"]["line_items"]
    by = {i["description"]: i for i in items}
    assert by["Washers"]["quantity"] is None and "quantity" in by["Washers"]["missing"]
    assert any("not zero" in w for w in by["Washers"]["warnings"])
    assert by["Sample spacer"]["quantity"] == 0.0 and by["Sample spacer"]["amount"] == 0.0 and not by["Sample spacer"]["missing"]
    rec = ex["invoice"]["reconciliation"]
    assert rec["status"] == "mismatch" and ex["invoice"]["total"]["value"] == 36.0
    check = next(c for c in rec["checks"] if c["status"] == "mismatch")
    assert check["difference"] == pytest.approx(1.0)


def test_unreadable_quantity_is_not_called_unprinted():
    ex = extract(make_pdf([(50, 60, "TAX INVOICE"), (50, 90, "Invoice No: SYN-002"),
                           (50, 220, "Description"), (300, 220, "Qty"), (370, 220, "Unit price"), (480, 220, "Amount"),
                           (50, 240, "Hinge pins"), (300, 240, "30 E4A"), (370, 240, "2.00"), (480, 240, "60.00"),
                           (50, 256, "Hex bolts"), (300, 256, "10"), (370, 256, "2.00"), (480, 256, "20.00"),
                           (370, 290, "Total"), (480, 290, "80.00")]), "application/pdf")
    it = next(i for i in ex["invoice"]["line_items"] if i["description"] == "Hinge pins")
    assert it["quantity"] is None and any("reads '30 E4A'" in w for w in it["warnings"])
    assert not any("not printed" in w for w in it["warnings"])


def test_code_with_an_odd_shape_is_flagged():
    rows = [{"sku": s, "warnings": []} for s in ("CT-001", "CT-002", "CT-03", "CT-004", "C-005")]  # confident OCR misreads
    _flag_odd_codes(rows)
    assert [bool(r["warnings"]) for r in rows] == [False, False, True, False, True]


def test_handwriting_font_note_is_flagged():
    ex = extract((FIX / "03_Cedar_Fulfilment" / "01_cold_chain_service_notice.pdf").read_bytes(), "application/pdf")
    assert [(f["type"], f["page"], f["text"]) for f in ex["review_flags"]] == [("handwritten", 2, "Logger export missing - ask depot")]


def test_unreadable_and_unsupported_inputs_fail_permanently():
    with pytest.raises(PermanentError) as e:
        extract((FIX / "04_OCR_And_Recovery" / "corrupted_invoice_expected_failure.pdf").read_bytes(), "application/pdf")
    assert e.value.code == "unreadable_pdf"
    with pytest.raises(PermanentError):
        extract(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40, "image/png")
