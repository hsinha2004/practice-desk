"""Deploy this repository to a Hugging Face Docker Space (free CPU tier: 2 vCPU / 16 GB).

    pip install huggingface_hub
    hf auth login                    # once; paste a token with write access
    python deploy/deploy_hf.py [space-name]

Creates (or updates) <your-user>/<space-name>, uploads the code, and sets the demo password as a private Space *secret*.
The password is generated here and printed once; put it in the private submission form. It is never written to the repo.
To re-deploy without changing it (reviewers already have it), pass it back in:  PD_DEMO_PASSWORD=<it> python deploy/deploy_hf.py
"""
import os
import secrets
import sys
from pathlib import Path

from huggingface_hub import HfApi

ROOT = Path(__file__).resolve().parent.parent
api = HfApi()
user = api.whoami()["name"]
space = f"{user}/{sys.argv[1] if len(sys.argv) > 1 else 'practice-desk'}"

api.create_repo(space, repo_type="space", space_sdk="docker", private=False, exist_ok=True)
password = os.environ.get("PD_DEMO_PASSWORD") or secrets.token_urlsafe(12)
api.add_space_secret(space, "PD_DEMO_PASSWORD", password)
for key, value in {"PD_SECURE_COOKIES": "1", "PD_DEMO_FAULTS": "1", "PD_WORKER_THREADS": "2"}.items():
    api.add_space_variable(space, key, value)
api.upload_folder(folder_path=str(ROOT), repo_id=space, repo_type="space",
                  allow_patterns=["app/**", "web/**", "fixtures/**", "prebuilt/**", "Dockerfile", "start.sh", "requirements.txt", ".dockerignore"],
                  commit_message="Deploy Practice Desk")
api.upload_file(path_or_fileobj=str(ROOT / "deploy" / "huggingface" / "README.md"), path_in_repo="README.md",
                repo_id=space, repo_type="space", commit_message="Space card")
url = f"https://{space.replace('/', '-').replace('_', '-').lower()}.hf.space"
print(f"\nSpace:    https://huggingface.co/spaces/{space}\nDemo URL: {url}   (building: ~5 min, then ~2 min to process the fixtures)")
print(f"Demo password (all seeded users): {password}\n")
