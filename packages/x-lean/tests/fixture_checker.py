#!/usr/bin/env python3
"""Fake con-leche/con-ron checker for chunker tests. Mode via FAKE_CHECKER_MODE."""

import os
import sys

path = sys.argv[-1]
mode = os.environ.get("FAKE_CHECKER_MODE", "pass")
if mode == "pass":
    print("checked %s: ok" % path)
elif mode == "declined":
    print("declined: arena: expr constructor at capacity", file=sys.stderr)
    sys.exit(2)
else:
    print("kernel rejected declaration in %s" % path, file=sys.stderr)
    sys.exit(1)
