"""Run the extraction pipeline on files and print a summary (or the full JSON with --json).

    python -m scripts.extract_cli fixtures/01_Juniper_Transit/01_steel_tax_invoice.pdf [--json out.json]
"""
import json
import sys
from pathlib import Path

from app.errors import PermanentError
from app.extract.pipeline import extract

MIME = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def summarise(path, res):
    print(f"\n=== {path.name}: {res['doc_type']} | {res['title']} | {res['timing_seconds']}s")
    for p in res["pages"]:
        nt = sum(1 for b in p["blocks"] if b["type"] == "table")
        rows = sum(len(b["rows"]) for b in p["blocks"] if b["type"] == "table")
        print(f"  p{p['page']} {p['route']} rot={p['rotation_applied']} blocks={len(p['blocks'])} tables={nt} rows={rows} flags={len(p['flags'])}")
    for pt in res["parties"]:
        g = pt["gstin"]["value"] if pt["gstin"] else None
        print(f"  party {pt['role']:<14} {pt['name']!r} gstin={g} aliases={pt['aliases']}")
    inv = res["invoice"]
    if inv:
        print(f"  no={inv['invoice_number'].get('value')} date={inv['date'].get('value')} cur={inv['currency'].get('value')} "
              f"vendor={inv['vendor'].get('value')} bill_to={inv['bill_to'].get('value')} orig={inv['original_invoice_ref'].get('value')}")
        print(f"  items={len(inv['line_items'])} subtotal={inv['subtotal'].get('value')} total={inv['total'].get('value')} "
              f"taxes={[t['value'] for t in inv['taxes']]} charges={[c['value'] for c in inv['charges']]}")
        for it in inv["line_items"][:3]:
            print(f"    {it['sku']} | {it['description']} | {it['hsn']} | {it['quantity']} {it['uom']} | {it['unit_price']} | {it['amount']} | missing={it['missing']}")
        r = inv["reconciliation"]
        print(f"  reconciliation={r['status']} " + "; ".join(f"{c['check']}: {c['status']} ({c['difference']:+})" for c in r["checks"]))
    for w in res["warnings"]:
        print(f"  ! {w['type']}: {w['message']}")
    for f in res["review_flags"][:12]:
        print(f"  ~ {f['type']} p{f['page']} {f.get('text')!r} conf={f.get('confidence')} {f['reasons'][0][:70]}")


def main():
    args = sys.argv[1:]
    out = None
    if "--json" in args:
        i = args.index("--json")
        out = args[i + 1]
        del args[i:i + 2]
    paths = [Path(a) for a in args]
    files = [f for p in paths for f in (sorted(p.rglob("*")) if p.is_dir() else [p]) if f.suffix.lower() in MIME]
    for f in files:
        try:
            res = extract(f.read_bytes(), MIME[f.suffix.lower()])
        except PermanentError as e:
            print(f"\n=== {f.name}: FAILED {e.code}: {e}")
            continue
        summarise(f, res)
        if out:
            Path(out).write_text(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
