#!/usr/bin/env python3
"""x-lean — a Lean compilation agent for one cluster node, over MCP.

The smallest request Lean understands is **one module**: a file with a module
name and its import closure. `lean -o M.olean M.lean` turns it into one olean;
the cluster's job is to hand the node that closure, collect the witness, and
link the outputs back together.

The tool is deliberately narrow:

    lean.plan        which modules can start, and what each node may build ahead
    lean.compile     build one module, hash-gated on its imports
    lean.link        copy verified witnesses into a LEAN_PATH store
    lean.reassemble  union partials, dedupe, rank, and surface gaps/conflicts
    lean.speculate   what this node can build now, and what it can only plan
    lean.status      node identity, toolchain and cache

One declared surface (`surface.json`) and one transport (this file), so the
tool list cannot drift from what is served.

A witness is the artifact plus its claim:

    { module, source_sha256, toolchain, imports[], fingerprint,
      olean_sha256, olean_path, node, speculative }

`fingerprint` is a Merkle hash over (module, source, toolchain, sorted import
fingerprints). It is the staleness key. `olean_sha256` is the artifact witness.
They are kept apart because they measure different things: a downstream olean can
be byte-identical after an upstream body changes (the interface did not move), so
the olean hash alone cannot decide whether a rebuild is required.

Nothing here talks to the network. `compile` writes its sandbox under `--work`
and materialises the declared import closure into `--store`; it never writes the
caller's checkout.
"""

import argparse
import collections
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mirror_store

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_SURFACE = HERE / "surface.json"
DEFAULT_ROOT = pathlib.Path(os.environ.get("TMPDIR", tempfile.gettempdir())) / "x-lean-node"
DEFAULT_WORK = DEFAULT_ROOT / "work"
DEFAULT_STORE = DEFAULT_ROOT / "store"
DEFAULT_ARTIFACTS = DEFAULT_ROOT / "artifacts"
DEFAULT_LEDGER = DEFAULT_ROOT / "mirrors.db"

MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_']*(\.[A-Za-z_][A-Za-z0-9_']*)*$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_SOURCE = 8 * 1024 * 1024
MAX_IMPORTS = 4096

CFG = {
    "node": socket.gethostname() or "node",
    "work": DEFAULT_WORK,
    "store": DEFAULT_STORE,
    "artifacts": DEFAULT_ARTIFACTS,
    "ledger": DEFAULT_LEDGER,
    "lean": shutil.which("lean") or str(pathlib.Path.home() / ".elan/bin/lean"),
    "surface": DEFAULT_SURFACE,
    "allow_dest": [],
    "max_parallel": max(1, int(os.environ.get("X_LEAN_MAX_PARALLEL") or (os.cpu_count() or 1))),
    "started": time.time(),
}
_LEAN_ID = None
_SLOTS = None
_SLOTS_LOCK = threading.Lock()
_IN_FLIGHT = 0
_IN_FLIGHT_LOCK = threading.Lock()


def _slots():
    """The node's compile slots: one Lean process per slot, no oversubscription."""
    global _SLOTS
    with _SLOTS_LOCK:
        if _SLOTS is None:
            _SLOTS = threading.BoundedSemaphore(max(1, int(CFG.get("max_parallel") or 1)))
        return _SLOTS


def _in_flight(delta):
    global _IN_FLIGHT
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT += delta
        return _IN_FLIGHT


class Refused(Exception):
    """A typed refusal. `code` is the BAML failure class to report."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text):
    return sha256_bytes(text.encode("utf-8"))


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def module_relpath(module):
    return module.replace(".", "/") + ".olean"


def module_sourcepath(module):
    return module.replace(".", "/") + ".lean"


def check_module(module):
    if not isinstance(module, str) or not MODULE_RE.match(module):
        raise Refused("MODULE_INVALID", "not a Lean module name: %r" % (module,))
    return module


def check_hash(value, what="hash"):
    if not isinstance(value, str) or not HASH_RE.match(value):
        raise Refused("HASH_INVALID", "%s is not a sha256: %r" % (what, value))
    return value


def lean_identity(refresh=False):
    """The node's Lean identity, cached.

    The version and commit are in the olean header; the platform is in the
    toolchain's own name. All three are part of a witness, because the same
    source built for another OS/CPU is a different claim about the artifact.
    """
    global _LEAN_ID
    if _LEAN_ID is not None and not refresh:
        return _LEAN_ID
    lean = CFG["lean"]
    try:
        out = subprocess.run([lean, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        _LEAN_ID = {"available": False, "error": str(exc), "version": None, "commit": None,
                    "platform": None, "arch": None, "os": None}
        return _LEAN_ID
    text = (out.stdout or "") + (out.stderr or "")
    version = None
    commit = None
    platform = None
    release = None
    m = re.search(r"version\s+([^,\s)]+)", text)
    if m:
        version = m.group(1)
    m = re.search(r"commit\s+([0-9a-f]+)", text)
    if m:
        commit = m.group(1)
    # Lean (version 4.36.0, arm64-apple-darwin24.6.0, commit 611c117b…, Release)
    m = re.search(r",\s*([^,]+),\s*commit", text)
    if m:
        platform = m.group(1).strip()
    m = re.search(r",\s*(Release|Debug)\s*\)", text)
    if m:
        release = m.group(1)
    arch = platform.split("-", 1)[0] if platform else None
    os_name = platform.split("-", 1)[1] if platform and "-" in platform else None
    _LEAN_ID = {
        "available": bool(version),
        "version": version,
        "commit": commit,
        "platform": platform,
        "arch": arch,
        "os": os_name,
        "release": release,
        "raw": text.strip(),
        "lean": lean,
    }
    return _LEAN_ID


def native_platform():
    """The platform this node builds for, or `unknown` when Lean is absent."""
    return lean_identity().get("platform") or "unknown"


def toolchain_id(spec=None):
    """A comparable toolchain id. `spec` may be a string or a witness object.

    A version or commit mismatch is `TOOLCHAIN_MISMATCH`; a platform/arch/OS
    mismatch is `PLATFORM_MISMATCH`. The two are kept apart because a slow node
    may farm work to a faster node on another architecture: that is a declared
    graft, not a broken toolchain.
    """
    ident = lean_identity()
    if not ident.get("available"):
        raise Refused("TOOLCHAIN_MISMATCH", "lean is not runnable at %s" % CFG["lean"])
    current = {
        "version": ident["version"],
        "commit": ident["commit"],
        "platform": ident["platform"],
        "arch": ident["arch"],
        "os": ident["os"],
    }
    if spec is None:
        return current
    if isinstance(spec, str):
        given = {"spec": spec}
    elif isinstance(spec, dict):
        given = spec
    else:
        raise Refused("TOOLCHAIN_MISMATCH", "toolchain must be a string or object")
    for key in ("version", "commit"):
        if given.get(key) and given.get(key) != current[key]:
            raise Refused(
                "TOOLCHAIN_MISMATCH",
                "toolchain %s=%s, node has %s" % (key, given.get(key), current[key]),
            )
    for key in ("platform", "arch", "os"):
        if given.get(key) and given.get(key) != current[key]:
            raise Refused(
                "PLATFORM_MISMATCH",
                "toolchain %s=%s, node has %s" % (key, given.get(key), current[key]),
            )
    return current


def import_fingerprints(imports):
    """Normalise an import list to [{module, fingerprint, olean_sha256}]."""
    if imports is None:
        return []
    if not isinstance(imports, list):
        raise Refused("IMPORT_INVALID", "imports must be a list")
    if len(imports) > MAX_IMPORTS:
        raise Refused("IMPORT_INVALID", "too many imports: %d" % len(imports))
    out = []
    for item in imports:
        if isinstance(item, str):
            out.append({"module": check_module(item)})
            continue
        if not isinstance(item, dict):
            raise Refused("IMPORT_INVALID", "import must be a name or object")
        module = check_module(item.get("module"))
        entry = {"module": module}
        if item.get("fingerprint"):
            entry["fingerprint"] = check_hash(item["fingerprint"], "import fingerprint")
        if item.get("olean_sha256"):
            entry["olean_sha256"] = check_hash(item["olean_sha256"], "import olean_sha256")
        if item.get("path"):
            entry["path"] = str(item["path"])
        out.append(entry)
    return out


def fingerprint_of(module, source_sha256, toolchain, imports):
    """Merkle fingerprint: the staleness key, not the artifact hash."""
    payload = {
        "module": module,
        "source_sha256": source_sha256,
        "toolchain": {
            "version": toolchain.get("version"),
            "commit": toolchain.get("commit"),
            "platform": toolchain.get("platform"),
        },
        "imports": sorted(
            [{"module": i["module"], "fingerprint": i.get("fingerprint") or ""} for i in imports],
            key=lambda x: x["module"],
        ),
    }
    return sha256_text(canonical(payload))


def witness_platform(w):
    """The platform a witness claims. A witness without one is `unknown`."""
    t = w.get("toolchain")
    if isinstance(t, dict) and t.get("platform"):
        return t["platform"]
    return w.get("platform") or w.get("arch") or "unknown"


def normalise_witness(w):
    if not isinstance(w, dict):
        raise Refused("WITNESS_INVALID", "a witness must be an object")
    module = check_module(w.get("module"))
    source_sha = w.get("source_sha256")
    if source_sha is not None:
        check_hash(source_sha, "source_sha256")
    fp = w.get("fingerprint")
    olean = w.get("olean_sha256")
    if fp is not None:
        check_hash(fp, "fingerprint")
    if olean is not None:
        check_hash(olean, "olean_sha256")
    imports = import_fingerprints(w.get("imports"))
    return {
        "module": module,
        "source_sha256": source_sha,
        "toolchain": w.get("toolchain"),
        "platform": witness_platform(w),
        "imports": imports,
        "fingerprint": fp,
        "olean_sha256": olean,
        "olean_path": w.get("olean_path"),
        "node": w.get("node"),
        "ordinal": w.get("ordinal"),
        "speculative": bool(w.get("speculative", False)),
        "hypothetical": bool(w.get("hypothetical", False)),
    }


# --- the ordinal, reassembled from partials -------------------------------


def _graph(modules, witnesses, edges=None):
    """module -> set(imports), plus the set of requested modules."""
    requested = [check_module(m) for m in (modules or [])]
    if not requested:
        requested = sorted({w["module"] for w in witnesses})
    req = set(requested)
    graph = {m: set() for m in requested}
    for w in witnesses:
        graph.setdefault(w["module"], set())
        for imp in w["imports"]:
            graph[w["module"]].add(imp["module"])
    for edge in edges or []:
        module = check_module(edge.get("module"))
        graph.setdefault(module, set())
        for imp in edge.get("imports") or []:
            graph[module].add(check_module(imp))
            req.add(module)
    return requested, req, graph


def _ranks(graph):
    """Longest-path rank from the roots. Returns (ranks, cycle_nodes). O(V + E).

    An import not present in `graph` is never resolved, so any module that
    depends on one stays in `cycle`, matching the original layer-by-layer rule.
    """
    indeg = {}
    dependents = {m: [] for m in graph}
    rank = {m: 0 for m in graph}
    for m, imps in graph.items():
        internal = {i for i in imps if i in graph}
        indeg[m] = len(internal) + (1 if len(internal) != len(imps) else 0)
        for i in internal:
            dependents[i].append(m)
    queue = collections.deque(sorted(m for m, d in indeg.items() if d == 0))
    resolved = set()
    while queue:
        m = queue.popleft()
        resolved.add(m)
        for child in dependents[m]:
            rank[child] = max(rank[child], rank[m] + 1)
            indeg[child] -= 1
            if indeg[child] == 0:
                queue.append(child)
    cycle = sorted(set(graph) - resolved)
    return rank, cycle


def reassemble(args):
    witnesses = [normalise_witness(w) for w in (args.get("witnesses") or [])]
    target_platform = args.get("target_platform") or native_platform()
    requested, req, graph = _graph(args.get("modules"), witnesses, args.get("edges"))
    by_module = {}
    for w in witnesses:
        if w["module"] in req or not args.get("modules"):
            by_module.setdefault(w["module"], []).append(w)

    chosen = {}
    conflicts = []
    variants = []
    mirrors = []
    alternatives = []
    platforms = {module: sorted({v.get("platform") or "unknown" for v in group})
                 for module, group in by_module.items()}
    for module, group in by_module.items():
        fingerprints = {v.get("fingerprint") for v in group if v.get("fingerprint")}
        oleans = {v.get("olean_sha256") for v in group if v.get("olean_sha256")}
        # A mirror group is recorded, not enforced. Two nodes that built the
        # same module are two witnesses; `identical` says whether they are the
        # same claim. A proof that requires identity opts in below.
        mirror = {
            "module": module,
            "count": len(group),
            "nodes": sorted({v.get("node") for v in group if v.get("node")}),
            "platforms": platforms[module],
            "fingerprints": sorted(fingerprints),
            "olean_sha256": sorted(oleans),
            "identical": len(group) > 1 and len(fingerprints) == 1 and len(oleans) == 1,
            "artifact_identical": len(group) > 1 and len(oleans) == 1,
        }
        mirrors.append(mirror)
        if len(fingerprints) > 1:
            # Two platforms may legitimately hold two claims for one module: a
            # farmed build and a native one. If the caller names the target
            # platform, choose that witness; otherwise choose deterministically
            # and record every other claim as an alternative.
            matches = [v for v in group
                       if (v.get("platform") or "unknown") == target_platform]
            if len(matches) == 1:
                pick = matches[0]
            else:
                pick = sorted(
                    group,
                    key=lambda v: ((v.get("platform") or "unknown") != target_platform,
                                   v.get("node") or "",
                                   v.get("platform") or ""),
                )[0]
            chosen[module] = pick
            variants.append({
                "module": module,
                "chosen": pick.get("platform") or "unknown",
                "platforms": mirror["platforms"],
                "fingerprints": mirror["fingerprints"],
            })
            for other in group:
                if other is pick:
                    continue
                alternatives.append({
                    "module": module,
                    "node": other.get("node"),
                    "platform": other.get("platform") or "unknown",
                    "fingerprint": other.get("fingerprint"),
                    "olean_sha256": other.get("olean_sha256"),
                })
            continue
        if len(oleans) > 1:
            # Two artifacts under one fingerprint cannot both be the claim, but
            # the scheduler still records the conflict and chooses one so the
            # ordinal can be assembled. `require_identical` is what refuses it.
            conflicts.append({"module": module, "olean_sha256": sorted(oleans)})
            chosen[module] = sorted(
                group,
                key=lambda v: ((v.get("platform") or "unknown") != target_platform,
                               v.get("node") or "",
                               v.get("platform") or ""),
            )[0]
            continue
        chosen[module] = group[0]

    # A foreign platform is a declared graft, not a gap: a slower node may farm
    # this module to a faster node on another arch. It is reported so the
    # consumer can decide to link it or rebuild natively.
    foreign = sorted(
        m for m, w in chosen.items()
        if (w.get("platform") or "unknown") != target_platform
    )
    ranks, cycles = _ranks({m: imps for m, imps in graph.items() if m in chosen or m in req})

    gaps = sorted(m for m in req if m not in chosen)
    # An internal import is one the request names; an external one is assumed
    # to live in the node's store and is reported, not counted as a gap.
    orphans = []
    external = set()
    for module, w in chosen.items():
        internal = [i["module"] for i in w["imports"] if i["module"] in req]
        for i in w["imports"]:
            if i["module"] not in req:
                external.add(i["module"])
        missing = [i for i in internal if i not in chosen]
        if missing:
            orphans.append({"module": module, "missing": sorted(missing)})
    ready = sorted(
        m for m in gaps
        if all(i["module"] in chosen or i["module"] not in req for i in (chosen.get(m, {}).get("imports") or []))
    )
    # A gap is ready when every import it declares is either witnessed or not
    # part of the request. No witness means no imports are known, so the
    # frontier is supplied by `edges` when the caller has them.
    if args.get("edges"):
        ready = sorted(
            m for m in gaps
            if all((imp in chosen or imp not in req) for imp in graph.get(m, set()))
        )

    ordinal = []
    for module, w in sorted(chosen.items(), key=lambda kv: (ranks.get(kv[0], 0), kv[0])):
        ordinal.append({
            "module": module,
            "rank": ranks.get(module, 0),
            "fingerprint": w.get("fingerprint"),
            "olean_sha256": w.get("olean_sha256"),
            "node": w.get("node"),
            "platform": w.get("platform") or "unknown",
            "foreign": module in foreign,
            "speculative": w.get("speculative", False),
            "hypothetical": w.get("hypothetical", False),
        })

    mirrored = [m for m in mirrors if m["count"] > 1]
    identical = [m["module"] for m in mirrored if m["identical"]]
    artifact_identical = [m["module"] for m in mirrored if m.get("artifact_identical")]
    non_identical = [m["module"] for m in mirrored if not m["identical"]]
    conflict_modules = [c["module"] for c in conflicts]
    mirrored_modules = {m["module"] for m in mirrored}
    identity_ready = (
        not non_identical
        and not conflict_modules
        and all(m in identical for m in requested)
    )
    artifact_ready = (
        not conflict_modules
        and all(m in artifact_identical for m in requested)
    )
    require_identical = bool(args.get("require_identical", False))
    require_artifact = bool(args.get("require_artifact_identical", False))
    hypothetical = sorted(m for m, w in chosen.items() if w.get("hypothetical"))
    # A hypothetical witness was compiled against a shim, not a proof. The
    # ordinal is not complete for a real claim until the shim is discharged.
    complete = not (gaps or cycles or orphans or hypothetical)
    return {
        "ok": complete
        and (not require_identical or identity_ready)
        and (not require_artifact or artifact_ready),
        "requested": requested,
        "ordinal": ordinal,
        "gaps": gaps,
        "ready": ready,
        "conflicts": conflicts,
        "variants": variants,
        "alternatives": alternatives,
        "mirrors": mirrors,
        "orphans": orphans,
        "external": sorted(external),
        "platforms": platforms,
        "target_platform": target_platform,
        "foreign": foreign,
        "cycles": cycles,
        "complete": complete,
        "identity": {
            "require_identical": require_identical,
            "require_artifact_identical": require_artifact,
            "proof_ready": identity_ready,
            "artifact_ready": artifact_ready,
            "mirrored": sorted(mirrored_modules),
            "identical": identical,
            "artifact_identical": artifact_identical,
            "non_identical": non_identical,
            "conflicts": conflict_modules,
        },
        "collections": {
            "witnessed": sorted(chosen),
            "gapped": gaps,
            "ready": ready,
            "speculative": sorted(m for m, w in chosen.items() if w.get("speculative")),
            "hypothetical": hypothetical,
            "mirror": [m["module"] for m in mirrored],
            "identical": identical,
            "artifact_identical": artifact_identical,
            "divergent": [v["module"] for v in variants],
            "conflict": conflict_modules,
            "orphan": sorted({o["module"] for o in orphans}),
            "external": sorted(external),
            "foreign": foreign,
        },
    }


# --- the plan: what can start, what can only be planned -------------------


def _cache_set(cache):
    out = {}
    for node, modules in (cache or {}).items():
        out[node] = {check_module(m) for m in modules}
    return out


def plan(args):
    witnesses = [normalise_witness(w) for w in (args.get("witnesses") or [])]
    requested, req, graph = _graph(args.get("modules"), witnesses, args.get("edges"))
    chosen = {}
    for w in witnesses:
        chosen.setdefault(w["module"], w)
    ranks, cycles = _ranks(graph)
    nodes = args.get("nodes")
    if not nodes and args.get("node"):
        nodes = [args["node"]]
    if not nodes:
        nodes = [CFG["node"]]
    nodes = [str(n) for n in nodes]
    if not nodes:
        nodes = [CFG["node"]]
    target_platform = args.get("target_platform") or native_platform()
    node_platforms = args.get("node_platforms") or {}
    platforms = {n: str(node_platforms.get(n) or native_platform()) for n in nodes}
    cache = _cache_set(args.get("node_cache"))
    for n in nodes:
        cache.setdefault(n, set())

    # An import outside the request is external: the node's store owns it, so
    # it does not block the cluster's frontier. It still has to be local before
    # that node may claim a witness.
    def satisfied(imp):
        return imp in chosen or imp not in req

    ready = sorted(
        m for m in req
        if m not in chosen and all(satisfied(imp) for imp in graph.get(m, set()))
    )
    gaps = sorted(m for m in req if m not in chosen)

    speculations = []
    for m in gaps:
        imports = sorted(graph.get(m, set()))
        missing = [i for i in imports if i not in chosen]
        for node in nodes:
            local = cache.get(node, set())
            platform = platforms.get(node) or "unknown"
            is_foreign = platform != target_platform
            entry = {
                "module": m,
                "node": node,
                "platform": platform,
                "foreign": is_foreign,
                "farm": is_foreign,
            }
            if all(i in chosen or i in local for i in imports):
                entry.update({
                    "action": "build-now",
                    "reason": "imports are witnessed or in this node's cache",
                    "missing": [],
                })
            else:
                entry.update({
                    "action": "plan",
                    "reason": "imports not available locally; reserve the work",
                    "missing": [i for i in missing if i not in local],
                })
            speculations.append(entry)

    assignments = {n: [] for n in nodes}
    for m in ready:
        imports = sorted(graph.get(m, set()))
        scored = []
        for n in nodes:
            locality = len([i for i in imports if i in cache.get(n, set())])
            scored.append((locality, -len(assignments[n]), n))
        scored.sort(reverse=True)
        assignments[scored[0][2]].append(m)

    # The critical path is the longest chain in the import DAG.
    best = {}

    def depth(m):
        if m in best:
            return best[m]
        imps = [i for i in graph.get(m, set()) if i in graph]
        best[m] = [m] if not imps else max((depth(i) for i in imps), key=len) + [m]
        return best[m]

    critical = []
    for m in graph:
        chain = depth(m)
        if len(chain) > len(critical):
            critical = chain

    return {
        "ok": not cycles,
        "requested": requested,
        "ranks": dict(sorted(ranks.items())),
        "frontier": ready,
        "gaps": gaps,
        "cycles": cycles,
        "critical_path": critical,
        "assignments": assignments,
        "speculations": speculations,
        "witnessed": sorted(chosen),
        "nodes": nodes,
        "target_platform": target_platform,
        "node_platforms": platforms,
    }


def speculate(args):
    out = plan(args)
    node = args.get("node") or CFG["node"]
    mine = [s for s in out["speculations"] if s["node"] == node]
    platform = out["node_platforms"].get(node, "unknown")
    return {
        "ok": out["ok"],
        "node": node,
        "platform": platform,
        "target_platform": out["target_platform"],
        "foreign": platform != out["target_platform"],
        "build_now": [s["module"] for s in mine if s["action"] == "build-now"],
        "plan": [s for s in mine if s["action"] == "plan"],
        "farm": [s for s in mine if s.get("farm")],
        "frontier": out["frontier"],
        "ranks": out["ranks"],
        "critical_path": out["critical_path"],
    }


# --- compile: one module, hash-gated imports ------------------------------


def _resolve_store(imports, store, work):
    """Materialise the import closure into a LEAN_PATH directory."""
    store = pathlib.Path(store).expanduser().resolve() if store else (work / "imports")
    store.mkdir(parents=True, exist_ok=True)
    for imp in imports:
        module = imp["module"]
        rel = module_relpath(module)
        dest = store / rel
        src = imp.get("path")
        if src:
            src = pathlib.Path(src).expanduser().resolve()
            if not src.is_file():
                raise Refused("IMPORT_MISSING", "import %s has no file at %s" % (module, src))
            actual = sha256_file(src)
            if imp.get("olean_sha256") and actual != imp["olean_sha256"]:
                raise Refused("IMPORT_HASH_MISMATCH", "import %s hash %s != %s" % (module, actual, imp["olean_sha256"]))
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        elif dest.is_file():
            actual = sha256_file(dest)
            if imp.get("olean_sha256") and actual != imp["olean_sha256"]:
                raise Refused("IMPORT_HASH_MISMATCH", "import %s hash %s != %s" % (module, actual, imp["olean_sha256"]))
        else:
            raise Refused("IMPORT_MISSING", "import %s is not in %s and has no path" % (module, store))
    return store


def _count_diagnostics(text):
    errors = len(re.findall(r"(?m)^.*\berror\b", text))
    warnings = len(re.findall(r"(?m)^.*\bwarning\b", text))
    sorries = len(re.findall(r"\bsorry\b", text))
    return {"errors": errors, "warnings": warnings, "sorries": sorries}


def compile_module(args):
    module = check_module(args.get("module"))
    source = args.get("source")
    source_path = args.get("source_path")
    if source is None and source_path is None:
        raise Refused("REQUEST_INVALID", "one of source or source_path is required")
    if source is not None and not isinstance(source, str):
        raise Refused("REQUEST_INVALID", "source must be a string")
    if source is not None and len(source.encode("utf-8")) > MAX_SOURCE:
        raise Refused("REQUEST_INVALID", "source exceeds %d bytes" % MAX_SOURCE)
    if source_path is not None:
        source_path = pathlib.Path(source_path).expanduser().resolve()
        if not source_path.is_file():
            raise Refused("REQUEST_INVALID", "source_path is not a file: %s" % source_path)
        if source is None:
            if source_path.stat().st_size > MAX_SOURCE:
                raise Refused("REQUEST_INVALID", "source exceeds %d bytes" % MAX_SOURCE)
            source = source_path.read_text(encoding="utf-8")
    source_sha = sha256_text(source)

    toolchain = toolchain_id(args.get("toolchain"))
    imports = import_fingerprints(args.get("imports"))
    timeout = args.get("timeout") or 120
    if not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > 900:
        raise Refused("REQUEST_INVALID", "timeout must be (0, 900]")

    run_id = "%s-%s" % (module.replace(".", "_"), uuid.uuid4().hex[:12])
    work = pathlib.Path(CFG["work"]) / run_id
    root = work / "root"
    outdir = work / "out"
    root.mkdir(parents=True, exist_ok=True)
    outdir.mkdir(parents=True, exist_ok=True)
    src = root / module_sourcepath(module)
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(source, encoding="utf-8")
    out = outdir / module_relpath(module)
    out.parent.mkdir(parents=True, exist_ok=True)

    store = _resolve_store(imports, args.get("store") or CFG["store"], work)
    lean_path = [str(store)]
    for p in args.get("lean_path") or []:
        lean_path.append(str(pathlib.Path(p).expanduser().resolve()))
    env = dict(os.environ)
    env["LEAN_PATH"] = os.pathsep.join(lean_path + ([env["LEAN_PATH"]] if env.get("LEAN_PATH") else []))

    mode = args.get("mode") or "build"
    if mode not in ("build", "check", "speculate"):
        raise Refused("REQUEST_INVALID", "mode must be build, check or speculate")
    cmd = [CFG["lean"], "-R", str(root)]
    if mode in ("build", "speculate"):
        cmd += ["-o", str(out)]
    cmd += [str(src)]

    started = time.time()
    slot = _slots()
    slot.acquire()
    _in_flight(1)
    try:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "failure_class": "BUILD_TIMEOUT",
                "module": module,
                "diagnostics": {"errors": 0, "warnings": 0, "sorries": 0},
                "stdout": "",
                "stderr": "timeout after %ss" % timeout,
                "command": cmd,
            }
    finally:
        _in_flight(-1)
        slot.release()
    elapsed = round((time.time() - started) * 1000)
    text = (proc.stdout or "") + (proc.stderr or "")
    diagnostics = _count_diagnostics(text)

    if proc.returncode != 0 or not out.is_file():
        code = "BUILD_FAILED"
        if "unknown module prefix" in text or "unknown module" in text:
            code = "IMPORT_MISSING"
        return {
            "ok": False,
            "failure_class": code,
            "module": module,
            "diagnostics": diagnostics,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "command": cmd,
            "elapsed_ms": elapsed,
        }

    olean_sha = sha256_file(out)
    fp = fingerprint_of(module, source_sha, toolchain, imports)
    witness = {
        "module": module,
        "source_sha256": source_sha,
        "toolchain": toolchain,
        "platform": toolchain.get("platform"),
        "imports": imports,
        "fingerprint": fp,
        "olean_sha256": olean_sha,
        "olean_path": str(out),
        "node": CFG["node"],
        "ordinal": args.get("ordinal"),
        "speculative": bool(args.get("speculative", mode == "speculate")),
        "hypothetical": bool(args.get("hypothetical", False)),
    }
    return {
        "ok": True,
        "module": module,
        "witness": witness,
        "diagnostics": diagnostics,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "command": cmd,
        "elapsed_ms": elapsed,
    }


# --- link: verified witnesses into a LEAN_PATH store ----------------------


def _allowed_dest(dest):
    dest = pathlib.Path(dest).expanduser().resolve()
    roots = [pathlib.Path(CFG["work"]).resolve(), pathlib.Path(CFG["store"]).resolve()]
    roots += [pathlib.Path(p).expanduser().resolve() for p in CFG["allow_dest"]]
    if not any(dest == r or r in dest.parents for r in roots):
        raise Refused("DEST_REFUSED", "dest %s is outside the allowed roots %s" % (dest, [str(r) for r in roots]))
    return dest


def _link_entry(w, olean_sha, foreign):
    return {
        "module": w["module"],
        "fingerprint": w.get("fingerprint"),
        "olean_sha256": olean_sha,
        "path": module_relpath(w["module"]),
        "node": w.get("node"),
        "platform": w.get("platform") or "unknown",
        "foreign": bool(foreign),
        "imports": [i["module"] for i in w["imports"]],
    }


def link(args):
    witnesses = [normalise_witness(w) for w in (args.get("witnesses") or [])]
    if not witnesses:
        raise Refused("REQUEST_INVALID", "witnesses is required")
    dest = _allowed_dest(args.get("dest") or CFG["store"])
    dest.mkdir(parents=True, exist_ok=True)
    hardlink = bool(args.get("hardlink", False))
    allow_foreign = bool(args.get("allow_foreign", False))
    native = native_platform()
    store_platform = args.get("target_platform") or native
    wanted = {w["module"]: w for w in witnesses}
    linked = []
    already = []
    missing = []
    conflicts = []
    foreign = []

    # The store's own index is a claim about what is there. A second
    # fingerprint at one module is refused even when the bytes happen to match:
    # the artifact agrees, the claim does not.
    index_path = dest / "links.json"
    previous = {}
    if index_path.is_file():
        try:
            old = json.loads(index_path.read_text(encoding="utf-8"))
            for entry in old.get("entries") or []:
                if entry.get("module"):
                    previous[entry["module"]] = entry
        except ValueError:
            previous = {}
    seen = {}
    accepted = []

    for w in witnesses:
        module = w["module"]
        fp = w.get("fingerprint")
        if module in seen and seen[module] != fp:
            conflicts.append({"module": module, "reason": "divergent fingerprint",
                              "have": seen[module], "wanted": fp})
            continue
        if module in previous and previous[module].get("fingerprint") and fp \
                and previous[module]["fingerprint"] != fp:
            conflicts.append({"module": module, "reason": "divergent fingerprint",
                              "have": previous[module]["fingerprint"], "wanted": fp})
            continue
        seen[module] = fp
        wp = w.get("platform") or "unknown"
        is_foreign = wp != store_platform
        if is_foreign and not allow_foreign:
            foreign.append({"module": module, "platform": wp, "target": store_platform, "native": native})
            continue
        olean = w.get("olean_path")
        if not olean or not pathlib.Path(olean).is_file():
            raise Refused("OLEAN_MISSING", "witness %s has no olean at %s" % (module, olean))
        actual = sha256_file(olean)
        if w.get("olean_sha256") and actual != w["olean_sha256"]:
            raise Refused("OLEAN_HASH_MISMATCH", "witness %s hash %s != %s" % (module, actual, w["olean_sha256"]))
        rel = module_relpath(module)
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and not hardlink:
            have = sha256_file(target)
            if have == actual:
                already.append({"module": module, "path": str(target),
                                "platform": wp, "foreign": is_foreign})
                accepted.append(_link_entry(w, actual, is_foreign))
                continue
            conflicts.append({"module": module, "have": have, "wanted": actual})
            continue
        if target.exists():
            target.unlink()
        if hardlink:
            try:
                os.link(olean, target)
            except OSError:
                shutil.copy2(olean, target)
        else:
            shutil.copy2(olean, target)
        linked.append({"module": module, "path": str(target), "olean_sha256": actual,
                       "platform": wp, "foreign": is_foreign})
        accepted.append(_link_entry(w, actual, is_foreign))

    # Linking is not just copying: every internal import must resolve in the
    # destination (or be part of this link). A linked module with a missing
    # import is a gap that would fail at the next node's compile.
    accepted_modules = {e["module"] for e in accepted}
    for w in witnesses:
        if w["module"] not in accepted_modules:
            continue
        for imp in w["imports"]:
            module = imp["module"]
            if module in wanted:
                continue
            if not (dest / module_relpath(module)).is_file():
                missing.append({"module": w["module"], "missing": module})

    touched = {e["module"]: e for e in accepted}
    entries = [e for m, e in previous.items() if m not in touched] + list(touched.values())
    entries.sort(key=lambda e: e["module"])
    index = {
        "version": 1,
        "node": CFG["node"],
        "generated": int(time.time()),
        "dest": str(dest),
        "entries": entries,
    }
    tmp = dest / (".links-%s.json" % uuid.uuid4().hex[:8])
    tmp.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, index_path)

    return {
        "ok": not (missing or conflicts or foreign),
        "dest": str(dest),
        "native_platform": native,
        "target_platform": store_platform,
        "allow_foreign": allow_foreign,
        "linked": linked,
        "already": already,
        "missing": missing,
        "conflicts": conflicts,
        "foreign": foreign,
        "links": str(index_path),
        "lean_path": str(dest),
    }


# --- artifact lifecycle: build locally, spill to CAS, rehydrate -------------


def _copy_verified(src, dst, expected=None):
    src = pathlib.Path(src).expanduser().resolve()
    dst = pathlib.Path(dst).expanduser().resolve()
    if not src.is_file():
        raise Refused("OLEAN_MISSING", "artifact is not a file: %s" % src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / (".tmp-%s" % uuid.uuid4().hex[:12])
    try:
        shutil.copyfile(src, tmp)
        actual = sha256_file(tmp)
        if expected is not None and actual != expected:
            raise Refused("OLEAN_HASH_MISMATCH",
                          "artifact %s hash %s != %s" % (src, actual, expected))
        os.replace(tmp, dst)
        return actual
    finally:
        if tmp.exists():
            tmp.unlink()


def _inside(path, roots):
    path = pathlib.Path(path).expanduser().resolve()
    return any(path == root or root in path.parents for root in roots)


def _ledger():
    return mirror_store.connect(CFG["ledger"])


def _artifact_locator(sha):
    return pathlib.Path(sha[:2]) / (sha + ".olean")


def cache(args):
    """Spill a verified olean to cold storage and rehydrate it on demand.

    The local work/store roots are a cache, not the archive. `put` copies the
    artifact into the content-addressed store and, with `evict`, removes the
    local copy only after the hash verifies. `get` materialises it again for a
    build. The ledger keeps the module -> sha -> locator mapping, so a restart
    can rehydrate the frontier without replaying the whole tree.
    """
    action = str(args.get("action") or "status")
    if action not in ("put", "get", "evict", "pin", "unpin", "list", "status"):
        raise Refused("REQUEST_INVALID", "action must be put, get, evict, pin, unpin, list or status")
    con = _ledger()
    cas = pathlib.Path(CFG["artifacts"]).expanduser().resolve()
    if action == "status":
        return {
            "ok": True,
            "node": CFG["node"],
            "artifacts": str(cas),
            "ledger": str(pathlib.Path(CFG["ledger"]).expanduser().resolve()),
            "counts": mirror_store.counts(con),
            "local_roots": [str(pathlib.Path(CFG["work"]).resolve()),
                            str(pathlib.Path(CFG["store"]).resolve())],
        }
    if action == "list":
        rows = mirror_store.query_artifacts(
            con,
            module=args.get("module"),
            sha=args.get("olean_sha256"),
            platform=args.get("platform"),
            state=args.get("state"),
            limit=int(args.get("limit") or 200),
        )
        return {"ok": True, "artifacts": rows}
    if action == "put":
        if not isinstance(args.get("witness"), dict):
            raise Refused("REQUEST_INVALID", "put needs a witness")
        w = normalise_witness(args["witness"])
        sha = w.get("olean_sha256")
        if not sha:
            raise Refused("REQUEST_INVALID", "the witness has no olean_sha256")
        src = args.get("path") or w.get("olean_path")
        if not src:
            raise Refused("REQUEST_INVALID", "put needs path or witness.olean_path")
        src_path = pathlib.Path(src).expanduser().resolve()
        if sha256_file(src_path) != sha:
            raise Refused("OLEAN_HASH_MISMATCH", "source %s does not match %s" % (src_path, sha))
        locator = _artifact_locator(sha)
        dst = cas / locator
        if not dst.is_file():
            _copy_verified(src_path, dst, sha)
        else:
            _copy_verified(dst, dst, sha)
        evict = bool(args.get("evict", False))
        local_path = str(src_path)
        state = "local"
        if evict:
            roots = [pathlib.Path(CFG["work"]).resolve(),
                     pathlib.Path(CFG["store"]).resolve()]
            roots += [pathlib.Path(p).expanduser().resolve() for p in CFG["allow_dest"]]
            if _inside(src_path, roots) and not _inside(src_path, [cas]):
                src_path.unlink()
                local_path = None
                state = "cold"
            else:
                raise Refused("DEST_REFUSED",
                              "refusing to evict %s: it is outside the work/store roots or inside the CAS"
                              % src_path)
        record = {
            "olean_sha256": sha,
            "module": w["module"],
            "fingerprint": w.get("fingerprint"),
            "platform": w.get("platform"),
            "toolchain": w.get("toolchain"),
            "source_sha256": w.get("source_sha256"),
            "size": dst.stat().st_size,
            "store": "file",
            "locator": str(locator),
            "state": state,
            "verified": bool(args.get("verified", False)),
            "pinned": bool(args.get("pinned", False)),
            "local_path": local_path,
        }
        row = mirror_store.record_artifact(con, record)
        return {"ok": True, "artifact": row, "path": str(dst), "state": state,
                "local_path": local_path, "evicted": state == "cold"}
    if action in ("pin", "unpin"):
        sha = args.get("olean_sha256")
        if not sha:
            raise Refused("REQUEST_INVALID", "%s needs olean_sha256" % action)
        rows = mirror_store.mark_artifact(con, sha, pinned=(action == "pin"))
        if not rows:
            raise Refused("OLEAN_MISSING", "no artifact for %s" % sha)
        return {"ok": True, "artifact": rows[0]}
    if action == "evict":
        sha = args.get("olean_sha256")
        module = args.get("module")
        if sha:
            rows = mirror_store.query_artifacts(con, sha=sha, limit=1)
        elif module:
            rows = mirror_store.query_artifacts(con, module=module, limit=200)
        else:
            raise Refused("REQUEST_INVALID", "evict needs olean_sha256 or module")
        if not rows:
            raise Refused("OLEAN_MISSING", "no artifact for %s" % (sha or module))
        force = bool(args.get("force", False))
        refused = []
        evicted = []
        for row in rows:
            if row.get("pinned") and not force:
                refused.append({"olean_sha256": row["olean_sha256"], "reason": "pinned"})
                continue
            local = row.get("local_path")
            if local:
                p = pathlib.Path(local).expanduser().resolve()
                if p.is_file() and not _inside(p, [cas]):
                    p.unlink()
            mirror_store.mark_artifact(con, row["olean_sha256"], state="cold", local_path=None)
            evicted.append(row["olean_sha256"])
        return {"ok": not refused, "evicted": evicted, "refused": refused}
    # get
    modules = args.get("modules") or []
    if modules and not isinstance(modules, list):
        raise Refused("REQUEST_INVALID", "modules must be a list")
    sha = args.get("olean_sha256")
    module = args.get("module")
    if not modules and not (sha or module):
        raise Refused("REQUEST_INVALID", "get needs olean_sha256, module or modules")
    dest = _allowed_dest(args.get("dest") or CFG["store"])
    targets = modules if modules else [module or sha]
    materialized = []
    missing = []
    for target in targets:
        if sha and not module:
            rows = mirror_store.query_artifacts(con, sha=sha, limit=1)
        else:
            rows = mirror_store.query_artifacts(
                con, module=target, platform=args.get("platform"), limit=200)
            if args.get("fingerprint"):
                rows = [r for r in rows if r.get("fingerprint") == args["fingerprint"]]
        if not rows:
            missing.append(target)
            continue
        row = sorted(rows, key=lambda r: (r.get("platform") != native_platform(), r["olean_sha256"]))[0]
        src = cas / row["locator"]
        if not src.is_file():
            missing.append(target)
            continue
        out = dest / module_relpath(row["module"])
        try:
            actual = _copy_verified(src, out, row["olean_sha256"])
        except Refused:
            missing.append(target)
            continue
        mirror_store.mark_artifact(con, row["olean_sha256"], state="local", local_path=str(out))
        materialized.append({"module": row["module"], "path": str(out),
                             "olean_sha256": actual, "fingerprint": row.get("fingerprint"),
                             "platform": row.get("platform"), "pinned": row.get("pinned")})
    return {"ok": not missing, "dest": str(dest), "materialized": materialized,
            "missing": missing, "lean_path": str(dest)}


# --- status ---------------------------------------------------------------


def status(_args=None):
    ident = lean_identity()
    return {
        "ok": True,
        "node": CFG["node"],
        "native_platform": ident.get("platform") or "unknown",
        "lean": ident,
        "work": str(pathlib.Path(CFG["work"]).resolve()),
        "store": str(pathlib.Path(CFG["store"]).resolve()),
        "artifacts": str(pathlib.Path(CFG["artifacts"]).resolve()),
        "ledger": str(pathlib.Path(CFG["ledger"]).resolve()),
        "allow_dest": [str(pathlib.Path(p).expanduser().resolve()) for p in CFG["allow_dest"]],
        "max_parallel": max(1, int(CFG.get("max_parallel") or 1)),
        "in_flight": int(_IN_FLIGHT),
        "uptime_s": round(time.time() - CFG["started"], 3),
        "tools": [t["name"] for t in load_surface(CFG["surface"])["tools"]],
        "read_only": False,
        "network": False,
    }


def adopt(args):
    """Turn an already-built artifact into a witness for a known run.

    A known run does not need a second compile. `adopt` verifies the olean and
    source, records the artifact's own toolchain (which may differ from this
    node's current Lean), and computes the same Merkle fingerprint a compile
    would. It is the bridge from a build tree to a claim.
    """
    module = check_module(args.get("module"))
    source_path = args.get("source_path")
    source_sha = None
    if source_path:
        source_path = pathlib.Path(source_path).expanduser().resolve()
        if not source_path.is_file():
            raise Refused("REQUEST_INVALID", "source_path is not a file: %s" % source_path)
        source_sha = sha256_file(source_path)
    olean_path = args.get("olean_path")
    if not olean_path:
        raise Refused("REQUEST_INVALID", "olean_path is required")
    olean_path = pathlib.Path(olean_path).expanduser().resolve()
    if not olean_path.is_file():
        raise Refused("OLEAN_MISSING", "olean is not a file: %s" % olean_path)
    olean_sha = sha256_file(olean_path)
    declared = args.get("olean_sha256")
    if declared is not None and declared != olean_sha:
        raise Refused("OLEAN_HASH_MISMATCH", "olean %s != %s" % (olean_sha, declared))
    spec = args.get("toolchain")
    if not isinstance(spec, dict):
        raise Refused("REQUEST_INVALID", "toolchain must be an object for an adopted artifact")
    toolchain = {
        "version": spec.get("version"),
        "commit": spec.get("commit"),
        "platform": spec.get("platform"),
        "arch": spec.get("arch"),
        "os": spec.get("os"),
    }
    if not all(toolchain.get(k) for k in ("version", "commit", "platform")):
        raise Refused("REQUEST_INVALID", "toolchain needs version, commit and platform")
    imports = import_fingerprints(args.get("imports"))
    fp = fingerprint_of(module, source_sha, toolchain, imports)
    return {
        "ok": True,
        "witness": {
            "module": module,
            "source_sha256": source_sha,
            "toolchain": toolchain,
            "platform": toolchain["platform"],
            "imports": imports,
            "fingerprint": fp,
            "olean_sha256": olean_sha,
            "olean_path": str(olean_path),
            "node": str(args.get("node") or CFG["node"]),
            "ordinal": args.get("ordinal"),
            "speculative": bool(args.get("speculative", False)),
            "hypothetical": bool(args.get("hypothetical", False)),
        },
    }


STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}


def target(args):
    """The address a claim has before it exists.

    A target is computed from the theorem name, the statement and the parent
    addresses — everything except the proof fingerprint, olean hash and
    toolchain. It names the claim that must come into existence, but it cannot
    know the sha or build tuple. In the 42i ordinal it is the `null` position;
    the finished claim is the `witnessNull` that resolves it.
    """
    module = check_module(args.get("module"))
    theorem = str(args.get("theorem") or "").strip()
    if not theorem:
        raise Refused("REQUEST_INVALID", "a target needs a theorem name")
    statement = args.get("statement")
    if not isinstance(statement, str) or not statement.strip():
        raise Refused("REQUEST_INVALID", "a target needs a statement")
    statement_sha = sha256_text(statement)
    built_on = sorted({str(a) for a in (args.get("built_on") or [])})
    payload = {
        "module": module,
        "theorem": theorem,
        "statement_sha256": statement_sha,
        "built_on": built_on,
    }
    address = "lean-target:" + sha256_text(canonical(payload))[:16]
    return {
        "ok": True,
        "target": {
            "address": address,
            "module": module,
            "theorem": theorem,
            "statement": statement,
            "statement_sha256": statement_sha,
            "built_on": built_on,
            "status": "paradoxical",
            "resolved": False,
            "note": "names a claim that does not yet have a proof sha or build tuple; the ordinal is null until a witness resolves it",
        },
    }


def targets(args):
    """A le.stalk collection of unresolved targets a peer can collect and build.

    Each target is the paradoxical address of a claim that does not yet exist.
    The collection carries the targets, their `composes` edges to parents, and a
    three-layer BOM whose runtime and artifacts are honestly `unverified`.
    """
    raw = args.get("targets") or []
    if not isinstance(raw, list) or not raw:
        raise Refused("REQUEST_INVALID", "a target collection needs at least one target")
    name = str(args.get("name") or "lean-targets")
    owner = str(args.get("owner") or CFG["node"])
    purpose = str(args.get("purpose") or "unresolved claims a peer may witness")
    snapshot = str(args.get("snapshot") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    resolved = []
    seen = {}
    duplicates = []
    for item in raw:
        if not isinstance(item, dict):
            raise Refused("REQUEST_INVALID", "each target must be an object")
        t = target(item)["target"]
        if t["address"] in seen:
            duplicates.append({"target": t["address"], "count": 2})
            continue
        seen[t["address"]] = t
        resolved.append(t)
    resolved.sort(key=lambda t: t["address"])
    edges = []
    bom = []
    for t in resolved:
        for parent in t["built_on"]:
            edges.append({"kind": "composes", "from": t["address"], "to": parent})
        bom.append({
            "target": t["address"],
            "shape": {
                "source": "the target",
                "entries": [{"name": "statement_sha256", "value": t["statement_sha256"]}],
            },
            "runtime": {
                "source": "not yet built",
                "unverified": True,
                "entries": [{"name": "lean", "value": "unverified"}],
            },
            "artifacts": {
                "source": "not yet built",
                "unverified": True,
                "entries": [{"name": "olean_sha256", "value": "unverified"}],
            },
        })
    payload = {"name": name, "owner": owner, "purpose": purpose, "snapshot": snapshot, "targets": resolved}
    collection_id = "lean-targets:" + sha256_text(canonical(payload))[:16]
    return {
        "ok": True,
        "collection": {
            "id": collection_id,
            "name": name,
            "owner": owner,
            "purpose": purpose,
            "snapshot": snapshot,
            "rule": "a set of paradoxical target addresses carried together at one snapshot",
            "may_be_empty": False,
            "count": len(resolved),
        },
        "targets": resolved,
        "edges": edges,
        "bom": bom,
        "duplicates": duplicates,
    }


def index(args):
    """Index modules as le.stalk pointers without compiling them.

    A pointer is virtual until an olean hash is supplied. The index is cheap: it
    records the module, source hash and imports, so a peer can plan and shard a
    tree without the artifact bytes.
    """
    raw = args.get("modules") or []
    if not isinstance(raw, list) or not raw:
        raise Refused("REQUEST_INVALID", "an index needs at least one module")
    pointers = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            raise Refused("REQUEST_INVALID", "each indexed module must be an object")
        module = check_module(item.get("module"))
        if module in seen:
            raise Refused("REQUEST_INVALID", "module %s is indexed twice" % module)
        seen.add(module)
        source_sha = item.get("source_sha256")
        if source_sha is not None:
            check_hash(source_sha, "source_sha256")
        olean_sha = item.get("olean_sha256")
        if olean_sha is not None:
            check_hash(olean_sha, "olean_sha256")
        status = item.get("status")
        if status is not None and status not in ("virtual", "shim", "witnessed"):
            raise Refused("REQUEST_INVALID", "status must be virtual, shim or witnessed")
        if status is None:
            status = "shim" if item.get("shim") else ("witnessed" if olean_sha else "virtual")
        if status == "witnessed" and not olean_sha:
            raise Refused("REQUEST_INVALID", "a witnessed pointer needs an olean_sha256")
        imports = []
        for imp in item.get("imports") or []:
            if isinstance(imp, str):
                imp = {"module": imp}
            if not isinstance(imp, dict):
                raise Refused("REQUEST_INVALID", "each import must be a name or object")
            name = check_module(imp.get("module"))
            imp_status = imp.get("status")
            if imp_status is not None and imp_status not in ("virtual", "shim", "witnessed"):
                raise Refused("REQUEST_INVALID", "import status must be virtual, shim or witnessed")
            if imp_status is None:
                imp_status = "shim" if imp.get("shim") else ("witnessed" if imp.get("olean_sha256") else "virtual")
            entry = {"module": name, "status": imp_status}
            if imp.get("olean_sha256"):
                entry["olean_sha256"] = check_hash(imp["olean_sha256"], "import olean_sha256")
            if imp.get("fingerprint"):
                entry["fingerprint"] = check_hash(imp["fingerprint"], "import fingerprint")
            imports.append(entry)
        imports.sort(key=lambda i: i["module"])
        payload = {"module": module, "source_sha256": source_sha,
                   "status": status, "imports": imports}
        address = "lean-pointer:" + sha256_text(canonical(payload))[:16]
        pointers.append({
            "address": address,
            "module": module,
            "source_sha256": source_sha,
            "olean_sha256": olean_sha,
            "status": status,
            "shim": status == "shim",
            "imports": imports,
        })
    pointers.sort(key=lambda p: p["module"])
    edges = []
    for p in pointers:
        for imp in p["imports"]:
            edge = {"kind": "composes", "from": p["address"], "to": imp["module"],
                    "status": imp["status"]}
            if imp.get("olean_sha256"):
                edge["claim"] = imp["olean_sha256"]
            edges.append(edge)
    bom = []
    for p in pointers:
        bom.append({
            "pointer": p["address"],
            "shape": {"source": "the index",
                      "entries": [{"name": "imports", "value": [i["module"] for i in p["imports"]] or "none"}]},
            "runtime": {"source": "the index", "unverified": True,
                        "entries": [{"name": "platform", "value": "unverified"}]},
            "artifacts": {"source": "the index", "unverified": p["status"] != "witnessed",
                          "entries": [{"name": "olean_sha256", "value": p["olean_sha256"] or "unverified"},
                                      {"name": "status", "value": p["status"]}]},
        })
    name = str(args.get("name") or "lean-index")
    owner = str(args.get("owner") or CFG["node"])
    snapshot = str(args.get("snapshot") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    collection_id = "lean-index:" + sha256_text(canonical({
        "name": name, "owner": owner, "snapshot": snapshot, "pointers": pointers}))[:16]
    return {
        "ok": True,
        "collection": {"id": collection_id, "name": name, "owner": owner,
                       "snapshot": snapshot, "rule": "indexed module pointers at one snapshot",
                       "may_be_empty": False, "count": len(pointers),
                       "virtual": sum(1 for p in pointers if p["status"] == "virtual"),
                       "shims": sum(1 for p in pointers if p["status"] == "shim")},
        "pointers": pointers,
        "edges": edges,
        "bom": bom,
    }


def shard(args):
    """Split an index into shards; boundary imports become virtual pointers."""
    raw = args.get("pointers") or []
    if not isinstance(raw, list) or not raw:
        raise Refused("REQUEST_INVALID", "a shard needs at least one pointer")
    nodes = args.get("nodes") or ["shard-0", "shard-1"]
    nodes = [str(n) for n in nodes]
    if len(nodes) < 2:
        raise Refused("REQUEST_INVALID", "a shard needs at least two nodes")
    by = str(args.get("by") or "hash")
    if by not in ("hash", "namespace"):
        raise Refused("REQUEST_INVALID", "by must be hash or namespace")
    by_module = {p["module"]: p for p in raw}
    external = {str(m) for m in (args.get("external") or [])}
    assignment = args.get("assignment") or {}
    index_of = {}
    for p in raw:
        if p["module"] in assignment:
            idx = int(assignment[p["module"]])
            if idx < 0 or idx >= len(nodes):
                raise Refused("REQUEST_INVALID", "assignment for %s is outside the node set" % p["module"])
            index_of[p["module"]] = idx
            continue
        key = p["module"].split(".")[0] if by == "namespace" else p["module"]
        index_of[p["module"]] = int(sha256_text(key)[:8], 16) % len(nodes)
    shards = [{"node": nodes[i], "modules": [], "boundary": [], "external": [],
               "ready": [], "blocked": [], "hypothetical": [], "copy": [],
               "virtual": []} for i in range(len(nodes))]
    for p in raw:
        idx = index_of[p["module"]]
        s = shards[idx]
        s["modules"].append(p["module"])
        if p["status"] == "virtual":
            s["virtual"].append(p["address"])
        boundary = []
        for imp in p["imports"]:
            im = imp["module"]
            if im in by_module:
                if index_of[im] != idx:
                    boundary.append({"module": p["module"], "import": im,
                                     "pointer": by_module[im]["address"],
                                     "status": by_module[im]["status"]})
            elif im in external:
                s["external"].append(im)
            else:
                # An import the index does not contain is a missing link, not a
                # free external. Name it as a virtual pointer unless the caller
                # declared it external (Mathlib, core).
                boundary.append({
                    "module": p["module"], "import": im,
                    "pointer": "lean-pointer:" + sha256_text("module:" + im)[:16],
                    "status": "virtual", "reason": "unindexed",
                })
        if boundary:
            s["boundary"].extend(boundary)
    # A virtual boundary blocks; a shim boundary lets the dependent be planned
    # hypothetically; a witnessed boundary is a copy the node can fill.
    blocked = {b["module"] for s in shards for b in s["boundary"] if b["status"] == "virtual"}
    hypothetical = {b["module"] for s in shards for b in s["boundary"] if b["status"] == "shim"}
    copy = {b["module"] for s in shards for b in s["boundary"] if b["status"] == "witnessed"}
    # Queue propagation instead of rescanning every pointer on each change: O(V + E).
    # Blocked dominates hypothetical, matching the import-precedence rule above.
    blocked = set(blocked)
    hypothetical = set(hypothetical)
    dependents = collections.defaultdict(list)
    for p in raw:
        for imp in p["imports"]:
            dependents[imp["module"]].append(p["module"])
    queue = collections.deque([(m, "blocked") for m in blocked]
                              + [(m, "hypothetical") for m in hypothetical if m not in blocked])
    while queue:
        src, kind = queue.popleft()
        for dst in dependents[src]:
            if dst in blocked or (kind == "hypothetical" and dst in hypothetical):
                continue
            if kind == "blocked":
                blocked.add(dst)
                queue.append((dst, "blocked"))
            else:
                hypothetical.add(dst)
                queue.append((dst, "hypothetical"))
    for s in shards:
        s["modules"].sort()
        s["external"] = sorted(set(s["external"]))
        s["blocked"] = sorted(m for m in s["modules"] if m in blocked)
        s["hypothetical"] = sorted(m for m in s["modules"] if m in hypothetical)
        s["copy"] = sorted(m for m in s["modules"] if m in copy)
        s["ready"] = sorted(m for m in s["modules"]
                            if m not in blocked and m not in hypothetical)
    return {
        "ok": True,
        "by": by,
        "shards": shards,
        "cross_edges": [b for s in shards for b in s["boundary"]],
        "note": "a virtual boundary blocks, a shim boundary makes its dependents hypothetical, and a witnessed boundary is a copy the node can fill",
    }


def shim(args):
    """Compile an interface shim for a module that is not yet proved.

    The shim is real Lean source made of `axiom`/`opaque` declarations. It
    produces an olean dependents can compile against, but it is not a proof; a
    dependent built with it is hypothetical until the real module discharges the
    shim.
    """
    module = check_module(args.get("module"))
    source = args.get("source")
    if not isinstance(source, str) or not source.strip():
        raise Refused("REQUEST_INVALID", "a shim needs an interface source")
    imports = import_fingerprints(args.get("imports"))
    out = compile_module({
        "module": module,
        "source": source,
        "imports": imports,
        "timeout": args.get("timeout") or 120,
        "speculative": True,
        "hypothetical": True,
        "store": args.get("store"),
        "lean_path": args.get("lean_path"),
    })
    if not out.get("ok"):
        return out
    w = out["witness"]
    return {
        "ok": True,
        "shim": {
            "module": module,
            "interface_sha256": w["source_sha256"],
            "shim_olean_sha256": w["olean_sha256"],
            "shim_olean_path": w["olean_path"],
            "target": args.get("target"),
            "status": "shim",
            "witness": w,
            "note": "an interface, not a proof; dependents compiled against it are hypothetical until discharge",
        },
    }


def fanout(args):
    """Plan a fan-out build with real modules and shims.

    A module is `real_ready` when every internal import is real; it is
    `hypothetical` when a shim is in its closure; it is `blocked` when an import
    is neither. `discharge_order` is the shim proof order.
    """
    witnesses = [normalise_witness(w) for w in (args.get("witnesses") or [])]
    requested, req, graph = _graph(args.get("modules"), witnesses, args.get("edges"))
    real = set(args.get("real") or []) | {w["module"] for w in witnesses}
    shims = {check_module(s) for s in (args.get("shims") or [])}
    external = {check_module(m) for m in (args.get("external") or [])}
    for module in shims:
        graph.setdefault(module, set())
    ranks, cycles = _ranks(graph)
    internal = set(graph) | req | shims | real
    nodes = sorted(internal, key=lambda m: (ranks.get(m, 0), m))
    state = {}
    for module in nodes:
        if module in real:
            state[module] = "real"
        elif module in shims:
            state[module] = "shim"
        else:
            imports = {i for i in graph.get(module, set()) if i in internal}
            missing = {i for i in graph.get(module, set()) if i not in internal and i not in external}
            if missing or any(state.get(i) in (None, "blocked") for i in imports):
                state[module] = "blocked"
            elif any(state.get(i) in ("shim", "hypothetical") for i in imports):
                state[module] = "hypothetical"
            else:
                state[module] = "real_ready"
    real_ready = [m for m in requested if state.get(m) == "real_ready"]
    hypothetical = [m for m in requested if state.get(m) == "hypothetical"]
    blocked = []
    for m in requested:
        if state.get(m) == "blocked":
            imports = graph.get(m, set())
            blocked.append({
                "module": m,
                "missing": sorted(i for i in imports
                                  if i not in internal and i not in external
                                  or state.get(i) in (None, "blocked")),
            })
    imported_shims = shims & (req | {i for imports in graph.values() for i in imports})
    discharge = sorted(imported_shims, key=lambda m: (ranks.get(m, 0), m))
    return {
        "ok": not cycles,
        "real_ready": sorted(real_ready),
        "hypothetical": sorted(hypothetical),
        "blocked": sorted(blocked, key=lambda b: b["module"]),
        "discharge_order": discharge,
        "shims": sorted(shims),
        "external": sorted(external),
        "ranks": dict(sorted(ranks.items())),
        "cycles": cycles,
        "note": "hypothetical builds are planning evidence; discharge the shims before accepting their dependents",
    }


def merge_targets(args):
    """Merge target collections from several peers, deduping by target address."""
    collections = args.get("collections") or []
    if not isinstance(collections, list) or not collections:
        raise Refused("REQUEST_INVALID", "merge needs at least one target collection")
    name = str(args.get("name") or "merged-targets")
    owner = str(args.get("owner") or CFG["node"])
    purpose = str(args.get("purpose") or "targets collected from peer nodes")
    snapshot = str(args.get("snapshot") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    by_addr = {}
    duplicates = {}
    conflicts = []
    sources = []
    for coll in collections:
        if not isinstance(coll, dict):
            raise Refused("REQUEST_INVALID", "each collection must be an object")
        sources.append({"id": coll.get("collection", {}).get("id") if isinstance(coll.get("collection"), dict) else coll.get("id"),
                        "owner": coll.get("collection", {}).get("owner") if isinstance(coll.get("collection"), dict) else coll.get("owner"),
                        "targets": len(coll.get("targets") or [])})
        for t in coll.get("targets") or []:
            if not isinstance(t, dict) or not t.get("address"):
                raise Refused("REQUEST_INVALID", "each merged target needs an address")
            address = t["address"]
            if address in by_addr:
                prev = by_addr[address]
                same = all(canonical(prev.get(k)) == canonical(t.get(k))
                           for k in ("module", "theorem", "statement_sha256", "built_on"))
                if same:
                    duplicates[address] = duplicates.get(address, 1) + 1
                else:
                    conflicts.append({"target": address, "reason": "same address, different fields"})
                continue
            by_addr[address] = dict(t)
    targets = sorted(by_addr.values(), key=lambda t: t["address"])
    edges = []
    bom = []
    for t in targets:
        for parent in t.get("built_on") or []:
            edges.append({"kind": "composes", "from": t["address"], "to": parent})
        bom.append({
            "target": t["address"],
            "shape": {"source": "the merged collection",
                      "entries": [{"name": "statement_sha256", "value": t.get("statement_sha256")}]},
            "runtime": {"source": "not yet built", "unverified": True,
                        "entries": [{"name": "lean", "value": "unverified"}]},
            "artifacts": {"source": "not yet built", "unverified": True,
                          "entries": [{"name": "olean_sha256", "value": "unverified"}]},
        })
    payload = {"name": name, "owner": owner, "purpose": purpose,
               "snapshot": snapshot, "targets": targets}
    collection_id = "lean-targets-merged:" + sha256_text(canonical(payload))[:16]
    return {
        "ok": not conflicts,
        "collection": {
            "id": collection_id,
            "name": name,
            "owner": owner,
            "purpose": purpose,
            "snapshot": snapshot,
            "rule": "a deduplicated union of peer target collections at one snapshot",
            "may_be_empty": False,
            "count": len(targets),
        },
        "targets": targets,
        "edges": edges,
        "bom": bom,
        "duplicates": [
            {"target": a, "count": c} for a, c in sorted(duplicates.items())
        ],
        "conflicts": conflicts,
        "sources": sources,
    }


def schedule(args):
    """Schedule witness builds for targets collected from peers.

    A target is ready when every address it `built_on` is resolved; otherwise it
    is blocked and named. The sections group the target graph by rank or by the
    same built_on closure, so a peer builds like with like.
    """
    raw = args.get("targets") or []
    if not isinstance(raw, list) or not raw:
        raise Refused("REQUEST_INVALID", "a schedule needs at least one target")
    by_addr = {}
    for item in raw:
        if not isinstance(item, dict):
            raise Refused("REQUEST_INVALID", "each target must be an object")
        address = item.get("address")
        if not address:
            address = target(item)["target"]["address"]
        t = dict(item)
        t["address"] = address
        t.setdefault("built_on", [])
        if not isinstance(t["built_on"], list):
            raise Refused("REQUEST_INVALID", "built_on must be a list")
        by_addr[address] = t
    done = set(args.get("resolved") or [])
    for address, t in by_addr.items():
        if t.get("resolved_by"):
            done.add(address)
            done.add(t["resolved_by"])
    for t in by_addr.values():
        t["resolved"] = t["address"] in done or bool(t.get("resolved_by"))
    # A child target may build_on a claim rather than another target. Map the
    # claim back to its target so rank/closure see the real dependency.
    claim_to_target = {
        t["resolved_by"]: address
        for address, t in by_addr.items()
        if t.get("resolved_by")
    }
    graph = {}
    for address, t in by_addr.items():
        parents = []
        for parent in t["built_on"]:
            mapped = parent if parent in by_addr else claim_to_target.get(parent)
            if mapped and mapped != address:
                parents.append(mapped)
        graph[address] = parents
    ranks, cycles = _ranks(graph)
    ready = []
    blocked = []
    for address, t in by_addr.items():
        if t["resolved"]:
            continue
        missing = [p for p in t["built_on"] if p not in done]
        if missing:
            blocked.append({"target": address, "missing": sorted(missing)})
        else:
            ready.append(address)
    nodes = args.get("nodes") or [CFG["node"]]
    nodes = [str(n) for n in nodes]
    assignments = {n: [] for n in nodes}
    for address in sorted(ready, key=lambda a: (ranks.get(a, 0), a)):
        node = min(nodes, key=lambda n: len(assignments[n]))
        assignments[node].append(address)
    by = str(args.get("by") or "rank")
    if by not in ("rank", "closure"):
        raise Refused("REQUEST_INVALID", "by must be rank or closure")
    groups = {}
    for address, t in by_addr.items():
        if by == "rank":
            key = "rank:%d" % ranks.get(address, 0)
            label = {"rank": ranks.get(address, 0)}
        else:
            closure = set()
            stack = list(graph.get(address, []))
            while stack:
                p = stack.pop()
                if p in closure:
                    continue
                closure.add(p)
                stack.extend(graph.get(p, []))
            key = "closure:" + sha256_text(canonical(sorted(closure)))[:16]
            label = {"closure": sorted(closure)}
        g = groups.setdefault(key, {**label, "key": key, "targets": []})
        g["targets"].append(address)
    sections = sorted(groups.values(), key=lambda g: (g.get("rank", 10**9), g["key"]))
    return {
        "ok": not cycles,
        "ready": sorted(ready),
        "blocked": sorted(blocked, key=lambda b: b["target"]),
        "resolved": sorted(done),
        "cycles": cycles,
        "sections": sections,
        "assignments": assignments,
        "ranks": dict(sorted(ranks.items())),
        "max_parallel": max(1, int(CFG.get("max_parallel") or 1)),
    }


def backwards(args):
    """Start from a goal, insert hypothetical targets, and run the graph backwards.

    The reverse order is the goal first, then the hypotheticals it assumes; the
    forward order is the roots first. This is a conditional plan, not a claim:
    the goal is a target with hypothetical parents, so it is `null` until those
    targets are witnessed.
    """
    goal_args = args.get("goal")
    if not isinstance(goal_args, dict):
        raise Refused("REQUEST_INVALID", "backwards needs a goal object")
    raw = args.get("hypotheticals") or []
    if not isinstance(raw, list) or not raw:
        raise Refused("REQUEST_INVALID", "backwards needs at least one hypothetical")
    hypotheticals = []
    for h in raw:
        if not isinstance(h, dict):
            raise Refused("REQUEST_INVALID", "each hypothetical must be an object")
        hypotheticals.append(target(h)["target"])
    hyp_by_addr = {h["address"]: h for h in hypotheticals}
    existing = sorted({str(a) for a in (goal_args.get("built_on") or [])})
    goal_built = sorted(set(existing) | set(hyp_by_addr))
    goal = target({**goal_args, "built_on": goal_built})["target"]

    children = {goal["address"]: sorted(hyp_by_addr)}
    for h in hypotheticals:
        children[h["address"]] = [p for p in h.get("built_on") or [] if p in hyp_by_addr]
    order = []
    seen = set()

    def walk(address):
        if address in seen:
            return
        seen.add(address)
        order.append(address)
        for parent in children.get(address, []):
            walk(parent)

    walk(goal["address"])
    edges = [{"kind": "composes", "from": goal["address"], "to": h["address"]}
             for h in hypotheticals]
    for h in hypotheticals:
        for parent in h.get("built_on") or []:
            edges.append({"kind": "composes", "from": h["address"], "to": parent})
    return {
        "ok": True,
        "status": "hypothetical",
        "goal": goal,
        "hypotheticals": hypotheticals,
        "assumes": sorted(hyp_by_addr),
        "edges": edges,
        "reverse_order": order,
        "forward_order": list(reversed(order)),
        "note": "run backwards first: the goal names the hypotheticals it assumes; the forward order is what must be built to discharge them",
    }


def resume(args):
    """Resume a target trajectory after a hypothetical became a claim.

    A child target built_on a hypothetical target is stale once that target is
    resolved by a claim. Resume rewrites the child's `built_on` from the old
    target to the claim, recomputes the child target address, and returns what a
    peer can pick up next without replaying the reverse plan.
    """
    raw = args.get("targets") or []
    if not isinstance(raw, list) or not raw:
        raise Refused("REQUEST_INVALID", "resume needs at least one target")
    by_addr = {}
    for item in raw:
        if not isinstance(item, dict) or not item.get("address"):
            raise Refused("REQUEST_INVALID", "each target needs an address")
        by_addr[item["address"]] = dict(item)
    claims = {a: t["resolved_by"] for a, t in by_addr.items() if t.get("resolved_by")}
    resolved_claims = set(claims.values()) | set(args.get("resolved") or [])
    next_targets = []
    blocked = []
    retargeted = []
    for address, t in by_addr.items():
        if t.get("resolved_by"):
            continue
        current = t
        changed = []
        new_built = []
        for parent in current.get("built_on") or []:
            if parent in claims:
                new_built.append(claims[parent])
                changed.append({"parent": parent, "claim": claims[parent]})
            else:
                new_built.append(parent)
        if changed:
            if not all(current.get(k) for k in ("module", "theorem", "statement")):
                raise Refused("REQUEST_INVALID", "a retargeted target needs module, theorem and statement")
            current = target({**current, "built_on": sorted(set(new_built))})["target"]
            retargeted.append({
                "from": address,
                "to": current["address"],
                "changes": changed,
            })
        missing = [p for p in current.get("built_on") or [] if p not in resolved_claims]
        if missing:
            blocked.append({"target": current["address"], "original": address, "missing": sorted(missing)})
        else:
            next_targets.append(current)
    return {
        "ok": True,
        "next": sorted(next_targets, key=lambda t: t["address"]),
        "blocked": sorted(blocked, key=lambda b: b["target"]),
        "retargeted": sorted(retargeted, key=lambda r: r["from"]),
        "resolved": sorted(claims),
        "claimed": sorted(resolved_claims),
        "note": "the next list is already retargeted on claims; a peer does not need the reverse plan",
    }


def claim(args):
    """A theorem claim as an address other stalks can build on.

    A module witness says "this module compiled". A claim says "this named
    theorem, with this statement, under these axioms, built on these prior
    addresses". The address is content-addressed over the claim and its
    ``built_on`` edges, so a dependent claim moves when the claim it leaned on
    moves. That is the difference between a path and an address.
    """
    module = check_module(args.get("module"))
    theorem = str(args.get("theorem") or "").strip()
    if not theorem:
        raise Refused("REQUEST_INVALID", "a claim needs a theorem name")
    statement = args.get("statement")
    statement_sha = sha256_text(statement) if isinstance(statement, str) and statement.strip() else None
    proof_fp = args.get("proof_fingerprint") or args.get("fingerprint")
    if proof_fp is not None:
        check_hash(proof_fp, "proof fingerprint")
    olean = args.get("olean_sha256")
    if olean is not None:
        check_hash(olean, "olean_sha256")
    platform = str(args.get("platform") or native_platform())
    try:
        sorries = int(args.get("sorries") or 0)
    except (TypeError, ValueError):
        raise Refused("REQUEST_INVALID", "sorries must be an integer")
    axioms = sorted({str(a) for a in (args.get("axioms") or [])})
    built_on = sorted({str(a) for a in (args.get("built_on") or [])})
    resolves = args.get("resolves")
    if resolves:
        target_payload = {
            "module": module,
            "theorem": theorem,
            "statement_sha256": statement_sha,
            "built_on": built_on,
        }
        expected = "lean-target:" + sha256_text(canonical(target_payload))[:16]
        if str(resolves) != expected:
            raise Refused(
                "TARGET_MISMATCH",
                "claim does not resolve %s; the target for this statement and built_on is %s"
                % (resolves, expected),
            )
    full = (
        statement_sha is not None
        and sorries == 0
        and all(a in STANDARD_AXIOMS for a in axioms)
    )
    payload = {
        "module": module,
        "theorem": theorem,
        "statement_sha256": statement_sha,
        "proof_fingerprint": proof_fp,
        "olean_sha256": olean,
        "platform": platform,
        "built_on": built_on,
    }
    address = "lean-claim:" + sha256_text(canonical(payload))[:16]
    record = {
        "address": address,
        "module": module,
        "theorem": theorem,
        "statement": statement if statement_sha else None,
        "statement_sha256": statement_sha,
        "proof_fingerprint": proof_fp,
        "olean_sha256": olean,
        "platform": platform,
        "sorries": sorries,
        "axioms": axioms,
        "built_on": built_on,
        "resolves": str(resolves) if resolves else None,
        "ordinal": "null -> witnessNull" if resolves else "witnessNull",
        "full": full,
        "reason": "statement, no sorry, standard axioms" if full else "not a full claim",
    }
    edges = [{"kind": "composes", "from": address, "to": module}]
    for parent in built_on:
        edges.append({"kind": "composes", "from": address, "to": parent})
    return {"ok": True, "claim": record, "edges": edges}


def sections(args):
    """Group a known run's modules by what they lean on: closure or rank.

    A module is verified in the context of its imports. Two modules with the
    same transitive closure are "like" and can be witnessed/checked as one
    section; a rank group is the weaker layer view. The graph is the known run;
    the witnesses say which positions are already verified.
    """
    witnesses = [normalise_witness(w) for w in (args.get("witnesses") or [])]
    requested, req, graph = _graph(args.get("modules"), witnesses, args.get("edges"))
    ranks, cycles = _ranks(graph)
    by = str(args.get("by") or "closure")
    if by not in ("closure", "rank"):
        raise Refused("REQUEST_INVALID", "by must be closure or rank")
    fp = {w["module"]: w.get("fingerprint") for w in witnesses}
    plat = {w["module"]: w.get("platform") for w in witnesses}

    # Merkle closure hash, in rank order so every import is already hashed.
    closure = {}
    for module in sorted(graph, key=lambda m: (ranks.get(m, 0), m)):
        payload = []
        for imp in sorted(graph.get(module, set())):
            payload.append({
                "module": imp,
                "fingerprint": fp.get(imp),
                "closure": closure.get(imp),
            })
        closure[module] = sha256_text(canonical(payload))[:16]

    groups = {}
    for module in requested:
        if by == "rank":
            key = "rank:%d" % ranks.get(module, 0)
            label = {"rank": ranks.get(module, 0)}
        else:
            key = "closure:" + closure.get(module, "")
            label = {"closure": closure.get(module)}
        group = groups.setdefault(key, {
            "key": key,
            **label,
            "modules": [],
            "witnessed": [],
            "missing": [],
            "platforms": [],
            "imports": [],
        })
        group["modules"].append(module)
        if module in fp:
            group["witnessed"].append(module)
            if plat.get(module):
                group["platforms"].append(plat[module])
        else:
            group["missing"].append(module)
        group["imports"].extend(sorted(graph.get(module, set())))
    out = []
    for group in groups.values():
        group["modules"].sort()
        group["witnessed"].sort()
        group["missing"].sort()
        group["platforms"] = sorted(set(group["platforms"]))
        group["imports"] = sorted(set(group["imports"]))
        group["min_rank"] = min((ranks.get(m, 0) for m in group["modules"]), default=0)
        out.append(group)
    out.sort(key=lambda g: (g["min_rank"], g["key"]))
    return {
        "ok": not cycles,
        "by": by,
        "groups": out,
        "ranks": dict(sorted(ranks.items())),
        "cycles": cycles,
        "requested": requested,
    }


def batch(args):
    """A le.stalk collection of streamed artifacts: snapshot, entries, edges, BOM.

    The batch is the unit a stream carries. It is a collection because the
    entries are evaluated together at one snapshot; it is a bill of materials
    because every entry says what it is made of and what carries it; and a
    cross-platform entry is a graft with the artifact hash as its claim.
    """
    raw = args.get("entries") or []
    if not isinstance(raw, list) or not raw:
        raise Refused("REQUEST_INVALID", "a batch needs at least one entry")
    name = str(args.get("name") or "lean-batch")
    owner = str(args.get("owner") or CFG["node"])
    purpose = str(args.get("purpose") or "a streamed set of build artifacts")
    snapshot = str(args.get("snapshot") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    native = native_platform()
    entries = []
    by_module = {}
    conflicts = []
    duplicate_counts = {}
    for item in raw:
        if not isinstance(item, dict):
            raise Refused("REQUEST_INVALID", "each batch entry must be an object")
        module = check_module(item.get("module"))
        sha = item.get("olean_sha256")
        if sha is not None:
            check_hash(sha, "olean_sha256")
        size = item.get("size")
        if size is not None:
            try:
                size = int(size)
            except (TypeError, ValueError):
                raise Refused("REQUEST_INVALID", "size must be an integer")
        platform = str(item.get("platform") or native)
        imports = import_fingerprints(item.get("imports"))
        entry = {
            "module": module,
            "olean_sha256": sha,
            "size": size,
            "platform": platform,
            "imports": imports,
        }
        if module in by_module:
            if by_module[module] != sha:
                conflicts.append({"module": module, "have": by_module[module], "wanted": sha})
            else:
                duplicate_counts[module] = duplicate_counts.get(module, 1) + 1
            continue
        by_module[module] = sha
        entries.append(entry)
    entries.sort(key=lambda e: e["module"])
    duplicates = [
        {"module": module, "count": count, "olean_sha256": by_module.get(module)}
        for module, count in sorted(duplicate_counts.items())
    ]
    edges = []
    for e in entries:
        for imp in e["imports"]:
            edges.append({"kind": "composes", "from": e["module"], "to": imp["module"]})
        if e["platform"] != native:
            edges.append({
                "kind": "graft",
                "from": e["module"],
                "to": "platform:" + e["platform"],
                "claim": e["olean_sha256"] or "unverified",
            })
    bom = []
    for e in entries:
        bom.append({
            "module": e["module"],
            "shape": {
                "source": "the entry",
                "entries": [{"name": "imports", "value": [i["module"] for i in e["imports"]] or "none"}],
            },
            "runtime": {
                "source": "the entry",
                "unverified": not bool(e["platform"]),
                "entries": [{"name": "platform", "value": e["platform"]}],
            },
            "artifacts": {
                "source": "the stream",
                "unverified": not bool(e["olean_sha256"]),
                "entries": [
                    {"name": "olean_sha256", "value": e["olean_sha256"] or "unverified"},
                    {"name": "size", "value": e["size"] if e["size"] is not None else "unverified"},
                ],
            },
        })
    payload = {"name": name, "owner": owner, "purpose": purpose, "snapshot": snapshot, "entries": entries}
    collection_id = "lean-batch:" + sha256_text(canonical(payload))[:16]
    return {
        "ok": not conflicts,
        "collection": {
            "id": collection_id,
            "name": name,
            "owner": owner,
            "purpose": purpose,
            "snapshot": snapshot,
            "rule": "a set of build artifacts carried together at one snapshot",
            "may_be_empty": False,
            "count": len(entries),
        },
        "entries": entries,
        "duplicates": duplicates,
        "edges": edges,
        "bom": bom,
        "conflicts": conflicts,
    }


def load_surface(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def dispatch(name, args):
    handlers = {
        "lean.status": lambda: status(args),
        "lean.plan": lambda: plan(args),
        "lean.compile": lambda: compile_module(args),
        "lean.link": lambda: link(args),
        "lean.cache": lambda: cache(args),
        "lean.reassemble": lambda: reassemble(args),
        "lean.speculate": lambda: speculate(args),
        "lean.adopt": lambda: adopt(args),
        "lean.target": lambda: target(args),
        "lean.targets": lambda: targets(args),
        "lean.index": lambda: index(args),
        "lean.shard": lambda: shard(args),
        "lean.shim": lambda: shim(args),
        "lean.fanout": lambda: fanout(args),
        "lean.merge": lambda: merge_targets(args),
        "lean.schedule": lambda: schedule(args),
        "lean.backwards": lambda: backwards(args),
        "lean.resume": lambda: resume(args),
        "lean.claim": lambda: claim(args),
        "lean.sections": lambda: sections(args),
        "lean.batch": lambda: batch(args),
    }
    if name not in handlers:
        raise Refused("TOOL_UNKNOWN", "unknown tool: %s" % name)
    return handlers[name]()


class Handler(BaseHTTPRequestHandler):
    surface = None

    def _reply(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply({"ok": True, "name": "x-lean", "node": CFG["node"],
                     "tools": [t["name"] for t in self.surface["tools"]]})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._reply({"jsonrpc": "2.0", "id": None,
                                "error": {"code": -32700, "message": "parse error"}})
        mid = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        try:
            if method == "initialize":
                result = {"protocolVersion": "2025-11-25",
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "x-lean", "version": "1.0.0"}}
            elif method == "tools/list":
                result = {"tools": self.surface["tools"]}
            elif method == "tools/call":
                name = params.get("name") or ""
                args = params.get("arguments") or params.get("input") or {}
                out = dispatch(name, args)
                result = {"content": [{"type": "text", "text": json.dumps(out)}]}
                if isinstance(out, dict) and out.get("ok") is False:
                    result["isError"] = True
            elif method == "ping":
                result = {}
            elif method == "notifications/initialized":
                return self._reply({})
            else:
                return self._reply({"jsonrpc": "2.0", "id": mid,
                                    "error": {"code": -32601, "message": "Method not found: %s" % method}})
            return self._reply({"jsonrpc": "2.0", "id": mid, "result": result})
        except Refused as exc:
            return self._reply({"jsonrpc": "2.0", "id": mid,
                                "result": {"content": [{"type": "text", "text": json.dumps(
                                    {"ok": False, "failure_class": exc.code, "error": exc.message})}],
                                    "isError": True}})
        except Exception as exc:  # a refusal is data, not a crash
            return self._reply({"jsonrpc": "2.0", "id": mid,
                                "error": {"code": -32603, "message": str(exc)}})

    def log_message(self, fmt, *args):
        sys.stderr.write("x-lean: " + (fmt % args) + "\n")


def main(argv=None):
    global _SLOTS
    ap = argparse.ArgumentParser(description="a Lean compilation agent for one cluster node, over MCP")
    ap.add_argument("--listen", default="127.0.0.1:9092")
    ap.add_argument("--node", default=CFG["node"])
    ap.add_argument("--work", default=str(CFG["work"]))
    ap.add_argument("--store", default=str(CFG["store"]))
    ap.add_argument("--artifacts", default=str(CFG["artifacts"]),
                    help="content-addressed artifact store; put the cold bytes here")
    ap.add_argument("--ledger", default=str(CFG["ledger"]),
                    help="SQLite ledger for witnesses, targets and artifact locators")
    ap.add_argument("--lean", default=CFG["lean"])
    ap.add_argument("--surface", default=str(CFG["surface"]))
    ap.add_argument("--max-parallel", type=int, default=None,
                    help="maximum concurrent Lean compiles; default the node's CPU count")
    ap.add_argument("--allow-dest", action="append", default=[],
                    help="extra absolute root that lean.link may write into")
    args = ap.parse_args(argv)
    CFG.update({
        "node": args.node,
        "work": pathlib.Path(args.work).expanduser().resolve(),
        "store": pathlib.Path(args.store).expanduser().resolve(),
        "artifacts": pathlib.Path(args.artifacts).expanduser().resolve(),
        "ledger": pathlib.Path(args.ledger).expanduser().resolve(),
        "lean": args.lean,
        "surface": pathlib.Path(args.surface).expanduser().resolve(),
        "allow_dest": args.allow_dest,
    })
    if args.max_parallel is not None:
        CFG["max_parallel"] = max(1, args.max_parallel)
        _SLOTS = None
    CFG["work"].mkdir(parents=True, exist_ok=True)
    CFG["store"].mkdir(parents=True, exist_ok=True)
    CFG["artifacts"].mkdir(parents=True, exist_ok=True)
    CFG["ledger"].parent.mkdir(parents=True, exist_ok=True)
    surface = load_surface(CFG["surface"])
    Handler.surface = surface
    host, port = args.listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    print("x-lean on http://%s:%s/mcp  node=%s  lean=%s  tools=%d"
          % (host, port, CFG["node"], lean_identity().get("version"), len(surface["tools"])), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
