#!/usr/bin/env python3
"""30-second liveness handshake: monitoring, not watching.

Emits a pinned handshake string only if the pinned Lean toolchain, Lake, and
x-lean status all answer within the 30-second budget. Otherwise fails loudly
so the CI job is cancelled in seconds instead of being watched for 20 minutes.
"""

import json
import os
import pathlib
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent))


EXPECTED = "HANDSHAKE:42i-cache-ready:v4.36.0:fc4f59e5"
BUDGET_S = 30


def main():
    t0 = time.monotonic()
    try:
        lean = subprocess.run(["lean", "--version"], capture_output=True, text=True, timeout=10)
        lake = subprocess.run(["lake", "--version"], capture_output=True, text=True, timeout=10)
        if "4.36.0" not in (lean.stdout + lean.stderr):
            raise RuntimeError("wrong lean version")
        if not lake.returncode == 0:
            raise RuntimeError("lake did not answer")
        # Empty statement: the minimal falsifier for the alarm's own environment.
        # The lean binary must exist and import Mathlib alone within budget.
        probe = subprocess.run(
            ["lean", str(pathlib.Path(__file__).resolve().parent.parent / "ChallengeParts/EnvProbe.lean")],
            capture_output=True, text=True, timeout=24,
        )
        if probe.returncode != 0:
            raise RuntimeError("empty import Mathlib failed: " + (probe.stdout + probe.stderr)[-200:])
        import server
        st = server.dispatch("lean.status", {})
        if not (st.get("lean") or {}).get("available"):
            raise RuntimeError("x-lean status unavailable")
    except Exception as exc:
        print(f"FAIL_FAST NO_HANDSHAKE_30S: {exc}", file=sys.stderr)
        return 1
    elapsed = round(time.monotonic() - t0, 2)
    if elapsed > BUDGET_S:
        print(f"FAIL_FAST HANDSHAKE_TOO_SLOW: {elapsed}s > {BUDGET_S}s", file=sys.stderr)
        return 1
    print(json.dumps({"handshake": EXPECTED, "elapsed_s": elapsed, "ok": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
