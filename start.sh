#!/bin/sh
# One container, two processes: the background worker (OCR/indexing) and the API.
# The worker is supervised by a restart loop; a crash mid-job is recovered by lease expiry (LLD/jobs.md).
set -e
mkdir -p "${PD_DATA_DIR:-/data}"
python -c "from app import db; db.init()"
( while true; do python -m app.worker || echo "worker exited ($?); restarting in 2s" >&2; sleep 2; done ) &
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-7860}" --proxy-headers --forwarded-allow-ips='*'
