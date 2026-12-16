"""Seeded demo tenants (the brief allows seeded memberships). Documents are NOT pre-extracted: the fixtures are
pushed through the normal upload path, so the worker processes them exactly like a user upload.

Firm A  Ledgerline Associates      owner priya, accountants arjun (Juniper, Cedar) and meera (Meridian),
                                   client user ops@juniper (Juniper only)
Firm B  Harbourview Tax Partners   owner sam, client workspace Pine Studio
All demo users share the password in PD_DEMO_PASSWORD.
"""
import logging

from app import auth, config, db, ingest

log = logging.getLogger("practice_desk.seed")

FIRMS = {
    "Ledgerline Associates": {
        "users": [("priya@ledgerline.test", "Priya Raman", "owner"), ("arjun@ledgerline.test", "Arjun Mehta", "accountant"),
                  ("meera@ledgerline.test", "Meera Iyer", "accountant"), ("ops@junipertransit.test", "Juniper Ops (client)", "client")],
        "workspaces": {
            "Juniper Transit": {"assign": ["arjun@ledgerline.test", "ops@junipertransit.test"],
                                "files": ["01_Juniper_Transit/01_steel_tax_invoice.pdf", "01_Juniper_Transit/02_timber_handwritten_scan.pdf",
                                          "01_Juniper_Transit/03_safety_footwear_invoice.pdf", "04_OCR_And_Recovery/01_text_invoice.pdf"]},
            "Meridian Venue Works": {"assign": ["meera@ledgerline.test"],
                                     "files": ["02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
                                               "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf",
                                               "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf",
                                               "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf"]},
            "Cedar Fulfilment": {"assign": ["arjun@ledgerline.test"],
                                 "files": ["03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf", "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf",
                                           "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf"]},
        },
    },
    "Harbourview Tax Partners": {
        "users": [("sam@harbourview.test", "Sam Okafor", "owner")],
        "workspaces": {"Pine Studio": {"assign": [], "files": ["04_OCR_And_Recovery/03_scanned_invoice.png"]}},
    },
}


def ensure_demo(with_files=True):
    conn = db.connect()
    if db.row(conn, "SELECT 1 AS x FROM firms WHERE name=?", "Ledgerline Associates"):
        return False
    t = db.now()
    pw = auth.hash_password(config.DEMO_PASSWORD)
    ids = {}
    with db.tx(conn):
        for firm, spec in FIRMS.items():
            fid = db.new_id("firm")
            conn.execute("INSERT INTO firms VALUES (?,?,?)", (fid, firm, t))
            for email, name, role in spec["users"]:
                uid = db.new_id("usr")
                ids[email] = uid
                conn.execute("INSERT INTO users VALUES (?,?,?,?,?)", (uid, email, name, pw, t))
                conn.execute("INSERT INTO memberships VALUES (?,?,?,?)", (fid, uid, role, t))
            for wname, w in spec["workspaces"].items():
                wid = db.new_id("ws")
                conn.execute("INSERT INTO workspaces (id, firm_id, name, created_at) VALUES (?,?,?,?)", (wid, fid, wname, t))
                for email in w["assign"]:
                    conn.execute("INSERT INTO assignments VALUES (?,?,?)", (wid, ids[email], t))
                w["_id"], w["_firm"] = wid, fid
    if with_files:
        for firm, spec in FIRMS.items():
            owner = ids[spec["users"][0][0]]
            for wname, w in spec["workspaces"].items():
                ws = {"id": w["_id"], "firm_id": w["_firm"]}
                for rel in w["files"]:
                    p = config.FIXTURES_DIR / rel
                    if p.exists():
                        ingest.accept(conn, ws, owner, p.name, p.read_bytes())
    log.info("demo tenants seeded")
    return True


def workspace_id(name):
    return db.row(db.connect(), "SELECT id FROM workspaces WHERE name=?", name)["id"]


def user(email):
    return db.row(db.connect(), "SELECT id, email, name FROM users WHERE email=?", email)
