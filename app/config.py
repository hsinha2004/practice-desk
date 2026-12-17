"""Runtime settings. Every value can be overridden with an environment variable (see .env.example)."""
import os
from pathlib import Path


def _int(name, default):
    return int(os.environ.get(name, default))


def _flag(name, default):
    return os.environ.get(name, default).lower() in ("1", "true", "yes", "on")


ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PD_DATA_DIR", ROOT / "data")).resolve()
FIXTURES_DIR = Path(os.environ.get("PD_FIXTURES_DIR", ROOT / "fixtures")).resolve()

# Input limits (documented in README "Input limits").
MAX_UPLOAD_BYTES = _int("PD_MAX_UPLOAD_MB", 25) * 1024 * 1024
MAX_PAGES = _int("PD_MAX_PAGES", 60)
MAX_PDFS_PER_WORKSPACE = _int("PD_MAX_PDFS_PER_WORKSPACE", 50)
MAX_FILES_PER_BATCH = _int("PD_MAX_FILES_PER_BATCH", 20)
MAX_IMAGE_PIXELS = _int("PD_MAX_IMAGE_PIXELS", 40_000_000)
MAX_QUEUED_JOBS_PER_FIRM = _int("PD_MAX_QUEUED_JOBS_PER_FIRM", 200)
MAX_QUEUED_JOBS_TOTAL = _int("PD_MAX_QUEUED_JOBS_TOTAL", 1000)  # all firms together: open sign-up cannot flood the workers

# Processing.
OCR_DPI = _int("PD_OCR_DPI", 200)
# OCR needs 400-950 MB per scanned page. Hosts with less memory turn it off: scans then fail at once with `ocr_disabled`
# (unless their exact bytes were prebuilt, see PREBUILT_DIR); text-layer PDFs are unaffected.
OCR_ENABLED = _flag("PD_OCR_ENABLED", "1")
OCR_DOC_BUDGET_SECONDS = _int("PD_OCR_DOC_BUDGET_SECONDS", 600)
WORKER_THREADS = _int("PD_WORKER_THREADS", 2)
FIRM_MAX_CONCURRENCY = _int("PD_FIRM_MAX_CONCURRENCY", 1)
MAX_ATTEMPTS = _int("PD_MAX_ATTEMPTS", 3)
LEASE_SECONDS = _int("PD_LEASE_SECONDS", 90)
POLL_SECONDS = float(os.environ.get("PD_POLL_SECONDS", "0.5"))

# Query reuse cache.
CACHE_TTL_SECONDS = _int("PD_CACHE_TTL_SECONDS", 900)
CACHE_MAX_ENTRIES = _int("PD_CACHE_MAX_ENTRIES", 2000)

# Bump when extraction output changes shape/quality, or answer composition changes:
# both are part of the cache key and of the extraction reuse check.
PIPELINE_VERSION = "extract-2026.12.3"
ANSWER_VERSION = "answer-2026.12.4"

# Demo / deployment.
SECURE_COOKIES = _flag("PD_SECURE_COOKIES", "0")
# A public deployment (secure cookies on) never falls back to the default password printed in this repo.
DEMO_PASSWORD = os.environ.get("PD_DEMO_PASSWORD") or ("" if SECURE_COOKIES else "practice-desk-demo")
SEED_DEMO = _flag("PD_SEED_DEMO", "1")
# Extraction output of the bundled fixtures, made at image build (scripts/prebuild.py), keyed by sha256. Lets a 0.1-CPU host
# re-seed the demo in seconds; any other upload still runs the full pipeline. Unset = always extract.
PREBUILT_DIR = Path(os.environ["PD_PREBUILT_DIR"]) if os.environ.get("PD_PREBUILT_DIR") else None
DEMO_FAULTS = _flag("PD_DEMO_FAULTS", "1")
SESSION_DAYS = _int("PD_SESSION_DAYS", 7)


def extraction_path(document_id):
    """Where a document's extraction JSON lives. Derived, never stored, so moving PD_DATA_DIR keeps working."""
    return DATA_DIR / "extractions" / f"{document_id}.json"
