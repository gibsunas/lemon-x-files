#!/usr/bin/env python3
"""Streaming overlapping export chunks for con-leche / con-ron.

A prefix of a Lean ndjson export is a valid export, but a whole 99.7 GB export
can exceed a checker's arena capacity. Each chunk here is:

    base_prefix + batch_i

so chunks overlap on `base_prefix` (keeping every declaration reference
resolvable) while `batch_i` partitions the rest. Every chunk is a valid,
prefix-ordered export under `max_lines`; coverage is the union of declarations
across chunks, never the sum of chunk sizes.
"""

import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.request

NAME_RE = re.compile(r'"name"\s*:\s*"([^"]+)"')


DEFAULT_LAYER_RULES = (
    ("core", ("Init.", "Lean.")),
    ("mathlib", ("Mathlib.",)),
    ("results", ("Results.", "Challenge.")),
)


def index_layers(export, rules=DEFAULT_LAYER_RULES, target_names=None):
    """Stream an export once and compute cumulative prefix boundaries per layer.

    A Lean ndjson export is in dependency order, so a prefix through any layer
    boundary is itself a valid export. Returns cumulative layers whose end_line
    can be used directly as frame/chunk boundaries.
    """
    targets = set(target_names or ())
    last, first, end_decls, counts = {}, {}, {}, {}
    total_lines, decls = 0, 0
    with open(export, "r", encoding="utf-8", errors="replace") as fh:
        for lineno, line in enumerate(fh, 1):
            total_lines = lineno
            m = NAME_RE.search(line[:4096])
            if not m:
                continue
            name = m.group(1)
            decls += 1
            if name in targets:
                layer = "results"
            else:
                layer = "other"
                for label, prefixes in rules:
                    if name.startswith(prefixes):
                        layer = label
                        break
            if lineno >= last.get(layer, 0):
                last[layer], end_decls[layer] = lineno, decls
            first.setdefault(layer, lineno)
            counts[layer] = counts.get(layer, 0) + 1
    layers, end, cum = [], 0, 0
    for label, _ in rules:
        if label not in last:
            continue
        end = max(end, last[label])
        cum = max(cum, end_decls[label])
        layers.append({
            "layer": label, "end_line": end,
            "cumulative_declarations": cum,
            "layer_declarations": counts[label],
            "first_line": first[label], "last_declaration_line": last[label],
        })
    if "other" in last:
        end = max(end, last["other"])
        cum = max(cum, end_decls["other"])
        layers.append({"layer": "other", "end_line": end,
                       "cumulative_declarations": cum,
                       "layer_declarations": counts["other"],
                       "first_line": first["other"],
                       "last_declaration_line": last["other"]})
    layers.append({"layer": "full", "end_line": total_lines,
                   "cumulative_declarations": decls,
                   "layer_declarations": 0, "first_line": 1,
                   "last_declaration_line": last.get("results", total_lines)})
    return {"layers": layers, "total_lines": total_lines,
            "total_declarations": decls, "counts": counts}


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def sha256_file(path, limit=None):
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as fh:
        for line in fh:
            h.update(line)
            n += 1
            if limit is not None and n >= limit:
                break
    return h.hexdigest(), n


def declarations_in(path):
    names = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = NAME_RE.search(line[:4096])
            if m:
                names.append(m.group(1))
    return names


def _copy_reflink_or_stream(src, dest):
    """Prefer a CoW clone so a shared base prefix is not duplicated on disk."""
    if shutil.which("cp"):
        for flags in (["-c"], ["--reflink=auto"]):
            proc = subprocess.run(["cp", *flags, str(src), str(dest)],
                                  capture_output=True)
            if proc.returncode == 0 and dest.is_file():
                return
    with open(src, "rb") as a, open(dest, "wb") as b:
        shutil.copyfileobj(a, b, 1 << 20)


def _append_frame(slice_path, frames_out):
    """Append one independent zstd frame for a slice; return its byte range in frames_out."""
    start = frames_out.tell()
    h = hashlib.sha256()
    proc = subprocess.Popen(["zstd", "-q", "-c", "-f", str(slice_path)],
                            stdout=subprocess.PIPE)
    try:
        for block in iter(lambda: proc.stdout.read(1 << 20), b""):
            h.update(block)
            frames_out.write(block)
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError("zstd frame encoding failed for %s" % slice_path)
    return {"byte_start": start, "byte_end": frames_out.tell(),
            "compressed_size": frames_out.tell() - start,
            "frame_sha256": h.hexdigest()}


def frame_bytes(source, byte_start, byte_end, allow_full_download=False):
    """Read exactly [byte_start, byte_end) from a local file or an HTTP Range source."""
    if isinstance(source, str) and source.startswith(("http://", "https://")):
        pass  # HTTP Range source below
    else:
        with open(source, "rb") as fh:
            fh.seek(byte_start)
            data = fh.read(byte_end - byte_start)
        if len(data) != byte_end - byte_start:
            raise ValueError("short local frame read")
        return data
    req = urllib.request.Request(
        str(source), headers={"Range": "bytes=%d-%d" % (byte_start, byte_end - 1)})
    with urllib.request.urlopen(req, timeout=1200) as resp:
        if resp.status == 206:
            data = resp.read()
            if len(data) != byte_end - byte_start:
                raise ValueError("short HTTP Range read")
            return data
        if allow_full_download:
            data = resp.read()
            return data[byte_start:byte_end]
    raise ValueError("server does not support HTTP Range for %s" % source)


def extract_frame(source, entry, out_path, allow_full_download=False):
    """Fetch one frame by byte range, verify both hashes, and decompress to out_path."""
    data = frame_bytes(source, entry["byte_start"], entry["byte_end"],
                       allow_full_download=allow_full_download)
    if hashlib.sha256(data).hexdigest() != entry["frame_sha256"]:
        raise ValueError("frame %s hash mismatch" % entry["key"])
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp")
    proc = subprocess.run(["zstd", "-d", "-q", "-c"], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError("zstd frame decode failed: " + proc.stderr.decode(errors="replace"))
    tmp.write_bytes(proc.stdout)
    sha, lines = sha256_file(tmp)
    if sha != entry["uncompressed_sha256"]:
        tmp.unlink(missing_ok=True)
        raise ValueError("slice %s hash mismatch" % entry["key"])
    if entry.get("lines") is not None and lines != entry["lines"]:
        tmp.unlink(missing_ok=True)
        raise ValueError("slice %s line count mismatch" % entry["key"])
    tmp.replace(out_path)
    return out_path


def build_chunks(export, out_dir, max_lines, base_lines, batch_lines,
                 checker="con-ron", toolchain="4.37.0-rc2", platform=None,
                 frames=True, boundaries=None, layer_names=None):
    """Stream an export once into base + batch files, then assemble chunk files.

    Either fixed `base_lines`/`batch_lines` slicing, or `boundaries`: cumulative
    prefix end-lines from `index_layers`, giving layer-aligned chunks.
    `max_lines` is the measured per-checker arena ceiling.
    """
    export = pathlib.Path(export)
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base_path = out_dir / "base.ndjson"
    batch_paths = []
    if boundaries is not None:
        slice_ends = list(boundaries)
        if not slice_ends or any(b <= 0 for b in slice_ends):
            raise ValueError("boundaries must be positive cumulative line numbers")
        if any(a >= b for a, b in zip(slice_ends, slice_ends[1:])):
            raise ValueError("boundaries must be strictly increasing")
        if any(b > max_lines for b in slice_ends):
            raise ValueError("a layer prefix exceeds max_lines=%d" % max_lines)
    else:
        if batch_lines < 1 or base_lines < 0 or max_lines < base_lines + batch_lines:
            raise ValueError("max_lines must be >= base_lines + batch_lines")
        slice_ends = []

    def boundary_at(i):
        if boundaries is not None:
            return boundaries[i - 1] if i - 1 < len(boundaries) else float("inf")
        return base_lines + (i - 1) * batch_lines

    # Single streaming pass over the whole export.
    with open(export, "r", encoding="utf-8", errors="replace") as fh:
        base_out = open(base_path, "w", encoding="utf-8")
        batch_out, batch_no = None, 0
        base_end = boundary_at(1)
        try:
            for lineno, line in enumerate(fh, 1):
                if lineno <= base_end:
                    base_out.write(line)
                    continue
                if batch_out is None:
                    batch_path = out_dir / ("batch_%04d.ndjson" % batch_no)
                    batch_out = open(batch_path, "w", encoding="utf-8")
                    batch_paths.append(batch_path)
                batch_out.write(line)
                if lineno >= boundary_at(batch_no + 2):
                    batch_out.close()
                    batch_out = None
                    batch_no += 1
        finally:
            base_out.close()
            if batch_out is not None:
                batch_out.close()

    base_sha, base_count = sha256_file(base_path)
    base_decls = declarations_in(base_path)
    frames_path = out_dir / "frames.zst"
    frames_out = open(frames_path, "wb") if frames else None
    frame_entries = []

    def add_frame(key, path, sha, lines, line_start, line_end, layer=None):
        meta = {"key": key, "path": str(path), "uncompressed_sha256": sha,
                "lines": lines, "line_start": line_start, "line_end": line_end,
                "layer": layer}
        if frames_out is not None:
            meta.update(_append_frame(path, frames_out))
        frame_entries.append(meta)
        return meta

    base_layer = layer_names[0] if layer_names else None
    base_frame = add_frame("base", base_path, base_sha, base_count, 1, base_count, base_layer)
    chunks = []
    line_cursor = base_count
    for idx, batch_path in enumerate(batch_paths):
        batch_sha, batch_count = sha256_file(batch_path)
        batch_decls = declarations_in(batch_path)
        batch_layer = (layer_names[idx + 1] if layer_names and idx + 1 < len(layer_names)
                       else None)
        # base + batch are consecutive slices of the upstream export.
        batch_frame = add_frame("batch_%04d" % idx, batch_path, batch_sha, batch_count,
                                line_cursor + 1, line_cursor + batch_count, batch_layer)
        line_cursor += batch_count
        chunk_path = out_dir / ("chunk_%04d.ndjson" % idx)
        _copy_reflink_or_stream(base_path, chunk_path)
        with open(batch_path, "rb") as src, open(chunk_path, "ab") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        sha, count = sha256_file(chunk_path)
        if count != base_count + batch_count:
            raise RuntimeError("chunk %s line count mismatch" % chunk_path)
        chunks.append({
            "chunk_id": "chunk_%04d" % idx,
            "path": str(chunk_path),
            "sha256": sha,
            "lines": count,
            "line_start": 1,
            "line_end": batch_frame["line_end"],
            "base_sha256": base_sha,
            "base_lines": base_count,
            "batch_path": str(batch_path),
            "base_frame": base_frame["key"],
            "batch_frame": batch_frame["key"],
            "checker": checker,
            "toolchain": toolchain,
            "platform": platform,
            "declarations": base_decls + batch_decls,
            "layer": (layer_names[idx + 1] if layer_names and idx + 1 < len(layer_names)
                      else None),
            "layer_end_line": batch_frame["line_end"],
        })
    if boundaries is not None:
        chunks.insert(0, {
            "chunk_id": "chunk_base",
            "path": str(base_path), "sha256": base_sha, "lines": base_count,
            "line_start": 1, "line_end": base_count,
            "base_sha256": base_sha, "base_lines": base_count,
            "batch_path": None, "base_frame": base_frame["key"],
            "batch_frame": None, "checker": checker, "toolchain": toolchain,
            "platform": platform, "declarations": base_decls,
            "layer": base_layer, "layer_end_line": base_count,
        })
    if frames_out is not None:
        frames_out.close()
    return {
        "source": str(export),
        "base": {"path": str(base_path), "sha256": base_sha, "lines": base_count,
                 "declarations": base_decls, "frame": base_frame["key"],
                 "layer": layer_names[0] if layer_names else None},
        "max_lines": max_lines,
        "layers": layer_names,
        "chunks": chunks,
        "frames": {
            "path": str(frames_path),
            "sha256": _sha256_file(frames_path) if frames else None,
            "size": frames_path.stat().st_size if frames else 0,
            "entries": frame_entries,
        },
    }


def verify_chunks(manifest):
    """Re-hash every chunk; a corrupted artifact is refused, never checked."""
    for desc in manifest["chunks"]:
        sha, lines = sha256_file(desc["path"])
        if sha != desc["sha256"]:
            raise ValueError("chunk %s hash mismatch" % desc["chunk_id"])
        if desc["lines"] != lines:
            raise ValueError("chunk %s line count mismatch" % desc["chunk_id"])
        if lines > manifest["max_lines"]:
            raise ValueError("chunk %s exceeds max_lines" % desc["chunk_id"])
    return len(manifest["chunks"])


def write_manifest(manifest, path):
    pathlib.Path(path).write_text(json.dumps(manifest, indent=2) + "\n")


def read_manifest(path):
    return json.loads(pathlib.Path(path).read_text())


def chunk_units(manifest):
    """plan_unit rows for the coordinator; expected_sha256 gates the checker."""
    return [{"unit_id": c["chunk_id"], "module": c["chunk_id"],
             "expected_sha256": c["sha256"]} for c in manifest["chunks"]]


def checker_command(checker_cmd, path):
    cmd = [str(x) for x in checker_cmd]
    jobs = os.environ.get("XLEAN_CHECKER_JOBS")
    if jobs and (cmd[0].endswith("con-leche") or cmd[0].endswith("con-ron")
                 or cmd[0] in ("con-leche", "con-ron")):
        cmd += ["--jobs=%s" % jobs]
    return cmd + [str(path)]


def check_chunk(desc, checker_cmd, expected_sha=None, timeout=None,
                toolchain="4.37.0-rc2", platform=None):
    """Run one pinned checker on one chunk and return a runner result dict.

    A 'declined' verdict is not a pass or a rejection: it is reported with an
    error_class so the coordinator marks the range declined and re-splits it.
    """
    sha, _ = sha256_file(desc["path"])
    want = expected_sha or desc["sha256"]
    if sha != want:
        return {"unit_id": desc["chunk_id"], "sha256": sha, "ok": False,
                "error_class": "HASH_MISMATCH: expected %s, got %s" % (want, sha)}
    cmd = checker_command(checker_cmd, desc["path"])
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        out, err = exc.stdout or "", exc.stderr or ""
        rc = 124
        err += "\ntimeout after %ss" % timeout
    elapsed_ms = int((time.monotonic() - started) * 1000)
    text = out + err
    log_sha = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    decls = set(desc.get("declarations") or [])
    coverage = [{"declaration": d, "sha256": hashlib.sha256(d.encode()).hexdigest(),
                 "checker": desc.get("checker", "con-ron")} for d in sorted(decls)]
    if rc == 0:
        ok, error_class = True, None
    else:
        ok = False
        m = re.search(r"declined:[^\r\n]*", text)
        error_class = ("declined: " + m.group(0).split("declined:", 1)[1].strip()
                       if m else "failed: exit %d" % rc)
    return {
        "unit_id": desc["chunk_id"],
        "sha256": sha,
        "toolchain": desc.get("toolchain") or toolchain,
        "platform": desc.get("platform") or platform,
        "ok": ok,
        "error_class": error_class,
        "elapsed_ms": elapsed_ms,
        "coverage": coverage,
        "observations": [{
            "tool": desc.get("checker", "checker"),
            "ok": bool(ok),
            "input_sha256": want,
            "output_sha256": log_sha,
            "failure_class": error_class,
            "elapsed_ms": elapsed_ms,
        }],
        "log_tail": text[-2000:],
    }
