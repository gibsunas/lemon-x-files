#!/usr/bin/env python3
"""stream_pair — stream a cache artifact to a witness node and stream the events back.

Three roles, one newline-delimited JSON protocol:

    send    read a file, emit manifest/chunk/end events on stdout
    recv    read those events on stdin, verify the artifact, compile a probe,
            emit begin/diagnostic/witness/done events on stdout
    record  read the recv events, compile the same probe locally, compare the
            witnesses, and write both to the SQLite mirror ledger

The stdio protocol is deliberate: it works over the existing SSH path through
jack with no new LAN bind and no inbound auth surface. Example:

    python3 scripts/stream_pair.py send --file .../Statements.olean \
      | ssh -J james@jack james@nanopi \
          'cd /tmp/x-lean && python3 scripts/stream_pair.py recv \
             --project ~/lean42i-build/repo \
             --lean ~/.elan/toolchains/leanprover--lean4---v4.33.1/bin/lean \
             --node nanopi --timeout 600' \
      | tee /tmp/nanopi-stream.jsonl

    python3 scripts/stream_pair.py record --events /tmp/nanopi-stream.jsonl \
        --project ~/rh-external-pinned-build/repo \
        --lean ~/.elan/toolchains/leanprover--lean4---v4.33.1/bin/lean \
        --db mirrors.db

The source uses the standard Mathlib postulate `RiemannZetaZerosOnLine` from the
`tree` project's `Statements.lean`. The cache file is `Statements.olean`; the
witness node compiles a probe that imports it.
"""

import argparse
import base64
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import mirror_store  # noqa: E402
import server  # noqa: E402

PROBE_SOURCE = """import Statements

#check RiemannZetaZerosOnLine

theorem nano_probe (h : RiemannZetaZerosOnLine) : RiemannZetaZerosOnLine := h
"""


def emit(event, **fields):
    payload = {"event": event}
    payload.update(fields)
    print(json.dumps(payload, sort_keys=True), flush=True)


def events(stream):
    for line in stream:
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except ValueError:
            continue


def lean_path(project):
    env = dict(os.environ)
    env["PATH"] = str(pathlib.Path.home() / ".elan/bin") + os.pathsep + env.get("PATH", "")
    out = subprocess.check_output(
        ["lake", "env", "printenv", "LEAN_PATH"],
        cwd=str(pathlib.Path(project).expanduser()),
        text=True,
        env=env,
        timeout=60,
    )
    return [p for p in out.strip().split(os.pathsep) if p]


def configure(project, lean, node, max_parallel):
    root = pathlib.Path(tempfile.mkdtemp(prefix="x-lean-stream-"))
    server.CFG.update({
        "work": root / "work",
        "store": root / "store",
        "allow_dest": [str(root)],
        "node": node,
        "max_parallel": max(1, max_parallel),
    })
    if lean:
        server.CFG["lean"] = str(pathlib.Path(lean).expanduser())
        server.lean_identity(refresh=True)
    server.CFG["work"].mkdir(parents=True, exist_ok=True)
    server.CFG["store"].mkdir(parents=True, exist_ok=True)
    return root, lean_path(project)


def cmd_send(args):
    if args.entry:
        paths = {}
        entries = []
        for spec in args.entry:
            if "=" not in spec:
                raise SystemExit("--entry needs MODULE=PATH: %r" % spec)
            module, path = spec.split("=", 1)
            path = pathlib.Path(path).expanduser()
            data = path.read_bytes()
            paths[module] = path
            entries.append({
                "module": module,
                "olean_sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "platform": server.native_platform(),
                "imports": [],
            })
        batch = server.batch({"name": args.name, "entries": entries})
        emit("batch.begin", collection=batch["collection"], entries=batch["entries"])
        for entry in batch["entries"]:
            path = paths[entry["module"]]
            data = path.read_bytes()
            emit("entry.begin", module=entry["module"], file=path.name,
                 size=len(data), sha256=entry["olean_sha256"])
            for seq, offset in enumerate(range(0, len(data), args.chunk_size)):
                chunk = data[offset:offset + args.chunk_size]
                emit("entry.chunk", module=entry["module"], seq=seq,
                     data=base64.b64encode(chunk).decode("ascii"))
            emit("entry.end", module=entry["module"], sha256=entry["olean_sha256"])
        emit("batch.end", collection=batch["collection"]["id"], count=len(batch["entries"]))
        return 0
    if not args.file:
        raise SystemExit("send needs --file or at least one --entry")
    path = pathlib.Path(args.file).expanduser()
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    emit("manifest", file=path.name, size=len(data), sha256=digest, chunk=args.chunk_size)
    for seq, offset in enumerate(range(0, len(data), args.chunk_size)):
        chunk = data[offset:offset + args.chunk_size]
        emit("chunk", seq=seq, data=base64.b64encode(chunk).decode("ascii"))
    emit("end", sha256=digest)
    return 0


def cmd_recv(args):
    cache = pathlib.Path(tempfile.mkdtemp(prefix="x-lean-cache-"))
    target = None
    digest = None
    received = 0
    mode = None
    targets = {}
    current = None
    for event in events(sys.stdin):
        kind = event.get("event")
        if kind == "batch.begin":
            mode = "batch"
            for entry in event.get("entries") or []:
                module = entry.get("module")
                if not module:
                    continue
                path = cache / (module.replace(".", "/") + ".olean")
                path.parent.mkdir(parents=True, exist_ok=True)
                targets[module] = {
                    "path": path,
                    "sha256": entry.get("olean_sha256"),
                    "size": entry.get("size"),
                }
            emit("batch.begin", collection=(event.get("collection") or {}).get("id"),
                 count=len(targets))
        elif kind == "entry.begin" and mode == "batch":
            current = targets.get(event.get("module"))
            if current:
                current["path"].parent.mkdir(parents=True, exist_ok=True)
                emit("entry.begin", module=event.get("module"),
                     file=str(current["path"]), size=event.get("size"))
        elif kind == "entry.chunk" and current is not None:
            data = base64.b64decode(event.get("data", ""))
            with open(current["path"], "ab") as fh:
                fh.write(data)
        elif kind == "entry.end" and current is not None:
            actual = hashlib.sha256(current["path"].read_bytes()).hexdigest()
            if current["sha256"] and actual != current["sha256"]:
                emit("entry.received", module=event.get("module"), ok=False,
                     expected=current["sha256"], actual=actual)
            else:
                emit("entry.received", module=event.get("module"), ok=True, sha256=actual)
            current = None
        elif kind == "batch.end":
            break
        elif kind == "manifest":
            mode = "single"
            target = cache / event.get("file", "cache.olean")
            digest = event.get("sha256")
            emit("cache.begin", file=str(target), size=event.get("size"))
        elif kind == "chunk" and target is not None:
            data = base64.b64decode(event.get("data", ""))
            with open(target, "ab") as fh:
                fh.write(data)
            received += len(data)
        elif kind == "end":
            break

    if mode == "batch":
        bad = []
        for module, item in targets.items():
            if not item["path"].is_file():
                bad.append({"module": module, "error": "missing"})
                continue
            actual = hashlib.sha256(item["path"].read_bytes()).hexdigest()
            if item["sha256"] and actual != item["sha256"]:
                bad.append({"module": module, "error": "hash", "actual": actual})
        if bad:
            emit("done", ok=False, error="batch verification failed", bad=bad)
            return 1
        emit("batch.received", count=len(targets),
             entries=sorted(targets))
    else:
        if target is None or not target.is_file():
            emit("done", ok=False, error="no cache artifact received")
            return 1
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if digest and actual != digest:
            emit("done", ok=False, error="cache hash mismatch", expected=digest, actual=actual)
            return 1
        emit("cache.received", file=str(target), size=received, sha256=actual)

    root, lp = configure(args.project, args.lean, args.node, args.max_parallel)
    source = pathlib.Path(args.source).expanduser().read_text() if args.source else PROBE_SOURCE
    emit("compile.begin", module=args.module, node=args.node, platform=server.native_platform())
    out = server.compile_module({
        "module": args.module,
        "source": source,
        "lean_path": [str(cache)] + lp,
        "timeout": args.timeout,
    })
    if out.get("stdout"):
        for line in out["stdout"].splitlines():
            if line.strip():
                emit("diagnostic", stream="stdout", text=line[:500])
    if out.get("stderr"):
        for line in out["stderr"].splitlines():
            if line.strip():
                emit("diagnostic", stream="stderr", text=line[:500])
    if not out.get("ok"):
        emit("done", ok=False, failure_class=out.get("failure_class"), module=args.module)
        return 1
    emit("witness", witness=out["witness"], diagnostics=out.get("diagnostics"))
    emit("done", ok=True, module=args.module)
    return 0


def cmd_recv_file(args):
    target = pathlib.Path(args.dest).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    digest = None
    received = 0
    for event in events(sys.stdin):
        kind = event.get("event")
        if kind == "manifest":
            digest = event.get("sha256")
            emit("file.begin", path=str(target), size=event.get("size"))
        elif kind == "chunk":
            data = base64.b64decode(event.get("data", ""))
            with open(target, "ab") as fh:
                fh.write(data)
            received += len(data)
        elif kind == "end":
            break
    if not target.is_file():
        emit("done", ok=False, error="no file received")
        return 1
    actual = hashlib.sha256(target.read_bytes()).hexdigest()
    if digest and actual != digest:
        emit("done", ok=False, error="file hash mismatch", expected=digest, actual=actual)
        return 1
    emit("file.received", path=str(target), size=received, sha256=actual)
    return 0


def cmd_record(args):
    remote = None
    for event in events(open(args.events, encoding="utf-8")):
        if event.get("event") == "witness":
            remote = event.get("witness")
            break
    if not remote:
        raise SystemExit("no witness event in %s" % args.events)

    root, lp = configure(args.project, args.lean, args.node, args.max_parallel)
    source = pathlib.Path(args.source).expanduser().read_text() if args.source else PROBE_SOURCE
    local_out = server.compile_module({
        "module": args.module,
        "source": source,
        "lean_path": lp,
        "timeout": args.timeout,
    })
    if not local_out.get("ok"):
        raise SystemExit("local compile failed: %s" % local_out.get("stderr", "")[:800])
    local = local_out["witness"]
    result = server.reassemble({
        "modules": [args.module],
        "witnesses": [local, remote],
        "require_artifact_identical": True,
    })
    db = pathlib.Path(args.db).expanduser()
    con = mirror_store.connect(db)
    try:
        mirror_store.record_witnesses(con, [local, remote])
        mirror_store.record_mirrors(con, result)
        counts = mirror_store.counts(con)
    finally:
        con.close()
    print(json.dumps({
        "ok": result["ok"],
        "module": args.module,
        "local": {"node": local["node"], "platform": local["platform"],
                  "fingerprint": local["fingerprint"], "olean_sha256": local["olean_sha256"]},
        "remote": {"node": remote["node"], "platform": remote["platform"],
                   "fingerprint": remote["fingerprint"], "olean_sha256": remote["olean_sha256"]},
        "mirror": result["mirrors"][0],
        "identity": result["identity"],
        "db": str(db),
        "counts": counts,
    }, indent=2))
    return 0 if result["ok"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="stream a cache artifact to a witness node and back")
    sub = ap.add_subparsers(dest="role", required=True)

    send = sub.add_parser("send")
    send.add_argument("--file")
    send.add_argument("--entry", action="append", default=[],
                      help="MODULE=PATH; repeat for a batch")
    send.add_argument("--name", default="lean-batch")
    send.add_argument("--chunk-size", type=int, default=65536)

    recv = sub.add_parser("recv")
    recv.add_argument("--project", required=True)
    recv.add_argument("--lean")
    recv.add_argument("--node", default="witness")
    recv.add_argument("--module", default="NanoProbe")
    recv.add_argument("--source")
    recv.add_argument("--timeout", type=float, default=600)
    recv.add_argument("--max-parallel", type=int, default=2)

    recv_file = sub.add_parser("recv-file")
    recv_file.add_argument("--dest", required=True)

    record = sub.add_parser("record")
    record.add_argument("--events", required=True)
    record.add_argument("--project", required=True)
    record.add_argument("--lean")
    record.add_argument("--node", default="local")
    record.add_argument("--module", default="NanoProbe")
    record.add_argument("--source")
    record.add_argument("--timeout", type=float, default=600)
    record.add_argument("--max-parallel", type=int, default=2)
    record.add_argument("--db", default="mirrors.db")

    args = ap.parse_args(argv)
    if args.role == "send":
        return cmd_send(args)
    if args.role == "recv":
        return cmd_recv(args)
    if args.role == "recv-file":
        return cmd_recv_file(args)
    if args.role == "record":
        return cmd_record(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
