#!/usr/bin/env python3
"""Typed, fail-closed cache restore from GitHub Actions artifacts.

'empty' is emitted only after a verified HTTP 200 with a valid token; missing
token, auth/scope failure, API error, or bad download is a critical cache
failure, never an empty state.
"""

import argparse
import io
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile

NAME = "replan-cache"


def get(url, token, accept="application/vnd.github+json"):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "42i-cache-restore",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", default="ChallengeParts/replan")
    p.add_argument("--name", default=NAME)
    args = p.parse_args()

    token = os.environ.get("GH_TOKEN") or ""
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    if not token:
        print("FAIL_FAST CACHE_AUTH_MISSING: GH_TOKEN absent", file=sys.stderr)
        return 1
    if not repo:
        print("FAIL_FAST CACHE_REPO_MISSING: GITHUB_REPOSITORY absent", file=sys.stderr)
        return 1

    status, raw = get(f"{api}/repos/{repo}/actions/artifacts?name={args.name}&per_page=1", token)
    if status != 200:
        print(f"FAIL_FAST CACHE_API_FAILED: HTTP {status} on artifact list", file=sys.stderr)
        return 1
    try:
        data = json.loads(raw.decode())
    except ValueError as exc:
        print(f"FAIL_FAST CACHE_API_BAD_JSON: {exc}", file=sys.stderr)
        return 1
    artifacts = data.get("artifacts") or []
    if not artifacts:
        print("CACHE_RESTORE:empty (verified 200, no prior artifact — agreed shared zero)")
        return 0

    aid = artifacts[0].get("id")
    url = artifacts[0].get("archive_download_url")
    if not aid or not url:
        print("FAIL_FAST CACHE_ARTIFACT_URL_MISSING", file=sys.stderr)
        return 1
    # GitHub's /zip endpoint 303-redirects to blob storage; urllib forwards the
    # bearer cross-host (401) and octet-stream Accept is 415. curl -L strips
    # auth on host change, matching GitHub's documented download flow.
    dl = subprocess.run(
        ["curl", "-fsSL", "-H", f"Authorization: Bearer {token}", "-L", url],
        capture_output=True, timeout=180,
    )
    if dl.returncode != 0:
        print(f"FAIL_FAST CACHE_DOWNLOAD_FAILED: artifact {aid}: {dl.stderr.decode()[-200:]}",
              file=sys.stderr)
        return 1
    blob = dl.stdout
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            zf.extractall(out)
    except zipfile.BadZipFile as exc:
        print(f"FAIL_FAST CACHE_UNZIP_FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"CACHE_RESTORE:restored:{aid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
