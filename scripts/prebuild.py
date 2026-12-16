"""Extract every bundled fixture once, at image build, into <dir>/<sha256>.json (see config.PREBUILT_DIR).

    python -m scripts.prebuild /app/prebuilt

Same pipeline, same version check as at runtime; files the pipeline rejects (the deliberately corrupted PDF) are skipped
and still fail at runtime as designed.
"""
import hashlib
import json
import sys
from pathlib import Path

from app import config, ingest
from app.errors import PermanentError
from app.extract.pipeline import extract

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
for f in sorted(config.FIXTURES_DIR.rglob("*")):
    if f.suffix.lower() not in ingest.ALLOWED_EXT:
        continue
    data = f.read_bytes()
    try:
        ex = extract(data, ingest.sniff(data, f.name))
    except PermanentError as e:
        print(f"skipped {f.name}: {e}")
        continue
    (out / f"{hashlib.sha256(data).hexdigest()}.json").write_text(json.dumps(ex))
    print(f"prebuilt {f.name}: {ex['page_count']} page(s) in {ex['timing_seconds']}s")
