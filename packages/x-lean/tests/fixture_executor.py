#!/usr/bin/env python3
"""Deterministic test executor: unit JSON in, result JSON out."""

import json
import os
import sys

unit = json.load(sys.stdin)
log = os.environ.get("XLEAN_EXEC_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"unit_id": unit["unit_id"]}) + "\n")
print(json.dumps({
    "unit_id": unit["unit_id"],
    "sha256": unit["expected_sha256"],
    "toolchain": "4.34.1",
    "platform": "x86_64-unknown-linux-gnu",
}))
