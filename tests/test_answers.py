"""Answers: grounded, workspace-scoped, buried clause, explicit not-found, and the reuse cache."""
import pytest

from app import config, db, ingest, seed
from app.search import answer
from tests.conftest import FIX, drain, owner_id, simple_pdf, ws

FILES = {
    "Juniper Transit": ["01_Juniper_Transit/01_steel_tax_invoice.pdf", "01_Juniper_Transit/03_safety_footwear_invoice.pdf",
                        "04_OCR_And_Recovery/01_text_invoice.pdf"],
    "Meridian Venue Works": ["02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
                             "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf",
                             "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf"],
    "Cedar Fulfilment": ["03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf", "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf"],
}


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    old = config.DATA_DIR
    config.DATA_DIR = tmp_path_factory.mktemp("answers")
    db.reset_connection()
    db.init()
    seed.ensure_demo(with_files=False)
    for name, files in FILES.items():
        w = ws(name)
        for f in files:
            assert ingest.accept(db.connect(), w, owner_id(w), f.split("/")[-1], (FIX / f).read_bytes())["status"] == "accepted"
    drain()
    assert db.row(db.connect(), "SELECT COUNT(*) AS n FROM documents WHERE status='ready'")["n"] == 8
    yield db.connect()
    db.reset_connection()
    config.DATA_DIR = old


def ask(name, q, doc=None):
    return answer.ask(db.connect(), ws(name), q, doc)


def test_same_question_different_workspace(corpus):
    j = ask("Juniper Transit", "Who supplied our steel?")
    m = ask("Meridian Venue Works", "Who supplied our steel?")
    assert "Northforge Steelworks" in j["summary"] and "Rivetlane" not in j["summary"]
    assert "Dockstep" not in j["summary"]  # its steel-toe boot rows are incidental next to a bill that is all steel
    assert "Rivetlane Metals Distribution" in m["summary"] and "Northforge" not in m["summary"]
    assert {c["document_id"] for p in j["parts"] for c in p["citations"]}.isdisjoint({c["document_id"] for p in m["parts"] for c in p["citations"]})


def test_supplier_of_a_minority_line_item(corpus):
    r = ask("Juniper Transit", "Who supplied the cable trays?")  # 1 of 3 rows on JT-2026-014, and on no other bill
    assert r["status"] == "answered" and "Northbay Supplies" in r["summary"]


def test_bill_named_by_its_goods(corpus):
    r = ask("Juniper Transit", "What is the total amount due on the steel invoice?")  # "steel" is in NST-441's rows, not its header
    assert "NST-441" in r["summary"] and "112,406.80" in r["summary"]


def test_form_field_answers(corpus):
    r = ask("Cedar Fulfilment", "How long was the shipment delayed?")
    assert "2 hours 45 minutes" in r["summary"] and r["parts"][0]["citations"][0]["page"] == 1
    r = ask("Meridian Venue Works", "When did Arcbeam's GST registration take effect?")
    assert "01 April 2026" in r["summary"]


def test_literal_words_beat_synonyms_and_cross_references(corpus):
    r = ask("Cedar Fulfilment", "When is a claim considered received?")  # 20.2, not the remedy-request clauses
    assert r["parts"][0]["citations"][0]["page"] == 20
    r = ask("Cedar Fulfilment", "What is the deadline for a standard shipment delay claim?")
    # 13.2 only *mentions* the standard deadline (to override it); the standard clause itself says 30 days
    assert "30" in r["parts"][0]["answer"] and r["parts"][0]["citations"][0]["page"] != 13


def test_list_question_returns_every_matching_row(corpus):
    p = ask("Cedar Fulfilment", "Which evidence records are still pending?")["parts"][0]
    assert "Transfer logger export" in p["answer"] and "Missing evidence statement" in p["answer"] and "Signed waybill" not in p["answer"]
    assert len(p["citations"]) == 2


def test_gstin_from_register_rows_and_invalid_values(corpus):
    r = ask("Meridian Venue Works", "What is the GSTIN of Mallowleaf Events?")
    assert r["status"] == "partial" and "05DEMOX0830D1ZX" in r["summary"] and "05DEMOX0879D1ZX" in r["summary"]  # rows differ: none chosen
    r = ask("Juniper Transit", "What is the GSTIN of Juniper Transit?")
    assert r["status"] == "partial" and "not a valid GSTIN format" in r["summary"]


def test_roles_kept_separate_and_gstin_from_registration(corpus):
    r = ask("Meridian Venue Works", "Who manufactured our steel, and what GSTIN belongs to the manufacturer?")
    assert "Arcbeam Rolling Works" in r["summary"]
    assert "05DEMOX0105A1ZX" in r["summary"]
    gst_part = next(p for p in r["parts"] if p["intent"].startswith("gstin"))
    assert "05DEMOX0071R1ZX" not in gst_part["answer"]  # the seller's GSTIN must not be attributed to the manufacturer
    assert any(c["page"] == 1 and "Registration" in c["title"] for c in gst_part["citations"])


def test_unstated_gstin_is_not_inferred(corpus):
    r = ask("Juniper Transit", "What GSTIN belongs to the manufacturer of the safety shoes?")
    assert "Lockstep Footwear Works" in r["summary"]
    assert answer.NOT_FOUND in r["summary"]
    assert "05DEMOX0119D1ZX" not in r["summary"]  # the seller Dockstep's GSTIN


def test_buried_clause_with_precedence(corpus):
    r = ask("Cedar Fulfilment", "What is the claim deadline for a delayed temperature-controlled shipment?")
    p = r["parts"][0]
    assert p["status"] == "answered" and "14 calendar days" in p["answer"]
    assert any(c["page"] == 13 for c in p["citations"])
    assert any(c["relation"] == "overridden" and c["page"] == 1 for c in p["conflicts"])
    assert len(r["evidence"]) <= 8  # bounded context, not the whole agreement


def test_not_found(corpus):
    r = ask("Cedar Fulfilment", "What is the late payment interest rate?")
    assert r["status"] == "not_found" and r["parts"][0]["answer"].startswith(answer.NOT_FOUND)
    assert not r["parts"][0]["citations"]


def test_single_document_scope(corpus):
    notice = db.row(corpus, "SELECT id FROM documents WHERE filename LIKE '01_cold_chain%'")["id"]
    r = ask("Cedar Fulfilment", "What is the claim deadline for a delayed temperature-controlled shipment?", notice)
    assert all(c["document_id"] == notice for p in r["parts"] for c in p["citations"])
    assert "14 calendar days" not in r["summary"]  # the notice itself does not state the deadline


def test_cache_reuse_and_invalidation(corpus):
    q = "What is the claim deadline for a delayed temperature-controlled shipment?"
    first = ask("Cedar Fulfilment", q + " ")          # normalisation: whitespace/case do not create a new key
    second = ask("Cedar Fulfilment", q.upper())
    assert second["cache"]["hit"] and second["cache"]["key"] == first["cache"]["key"]
    assert second["parts"] == first["parts"]
    assert not ask("Juniper Transit", q)["cache"]["hit"]  # never shared across workspaces
    # a new document becoming ready bumps the index version -> fresh computation with a new key
    w = ws("Cedar Fulfilment")
    ingest.accept(corpus, w, owner_id(w), "memo.pdf", simple_pdf("Internal memo about pallets"))
    drain()
    third = ask("Cedar Fulfilment", q)
    assert not third["cache"]["hit"] and third["cache"]["key"] != first["cache"]["key"]
    assert third["cache"]["index_version"] == first["cache"]["index_version"] + 1


def test_cache_key_includes_model_versions(corpus, monkeypatch):
    q = "Who supplied our steel?"
    a = ask("Juniper Transit", q)
    monkeypatch.setattr(config, "ANSWER_VERSION", "answer-next")
    b = ask("Juniper Transit", q)
    assert not b["cache"]["hit"] and b["cache"]["key"] != a["cache"]["key"]
