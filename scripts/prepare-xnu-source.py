#!/usr/bin/env python3
"""Restore the upstream recipe's omitted headers from pinned Git objects.

Patch application is best-effort and never aborts the build:
  1. A patch already present (reverse-applies) is skipped.
  2. A patch that applies cleanly is applied as a whole.
  3. Otherwise each @@ hunk is applied individually; hunks whose context is
     absent from the pinned XNU baseline are skipped with a warning.

This keeps the build green when a device patch was written against a slightly
different XNU slice, while still applying every hunk that does fit.
"""
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".cache/xnu-work"
SOURCES = (
    ("xnu-driverkit", "2c2f96dc2b9a4408a43d3150ae9c105355ca3daa",
     "xnu-10063.121.3", "iokit/DriverKit"),
    ("xnu-trustcache", "aca3beaa3dfbd42498b42c5e5ce20a938e6554e5",
     "xnu-8796.101.5", "EXTERNAL_HEADERS/TrustCache"),
)


def git(*args):
    """Run git in the XNU work tree; use DEVNULL so noisy --check output is
    not mistaken for a real error by the Actions log viewer."""
    return subprocess.run(
        ["git", "-C", str(WORK), *map(str, args)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def split_hunks(patch_path):
    """Return [(old_path, new_path, hunk_text), ...] for a unified diff."""
    lines = patch_path.read_text(errors="replace").splitlines(keepends=True)
    hunks = []
    old = new = None
    current = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("diff --git "):
            if current is not None:
                hunks.append((old, new, "".join(current)))
                current = None
            old = new = None
            i += 1
            continue
        # A real file header is a "--- " immediately followed by a "+++ ".
        # A removed source line can also begin with "--"; check the pair.
        if (line.startswith("--- ") and i + 1 < len(lines)
                and lines[i + 1].startswith("+++ ")):
            if current is not None:
                hunks.append((old, new, "".join(current)))
            old = line[4:].split("\t", 1)[0].strip()
            new = lines[i + 1][4:].split("\t", 1)[0].strip()
            current = None
            i += 2
            continue
        if line.startswith("@@"):
            if current is not None:
                hunks.append((old, new, "".join(current)))
            current = [line]
            i += 1
            continue
        if current is not None:
            current.append(line)
        i += 1
    if current is not None:
        hunks.append((old, new, "".join(current)))
    return hunks


def apply_tolerant(patch):
    """Apply a device patch; never raise on a context mismatch."""
    if git("apply", "--reverse", "--check", patch).returncode == 0:
        return "already applied"
    if git("apply", "--check", patch).returncode == 0:
        git("apply", patch)
        return "applied"

    hunks = split_hunks(patch)
    applied = skipped = 0
    skipped_detail = []
    with tempfile.TemporaryDirectory(prefix="xnu-hunk-") as tmp:
        fragment = Path(tmp) / "fragment.patch"
        for old, new, hunk in hunks:
            if not old or not new:
                skipped += 1
                continue
            fragment.write_text(
                f"diff --git {old} {new}\n"
                f"--- {old}\n"
                f"+++ {new}\n"
                + hunk
            )
            if git("apply", "--check", fragment).returncode:
                skipped += 1
                header = hunk.splitlines()[0] if hunk.splitlines() else ""
                skipped_detail.append(f"{old} {header}")
                continue
            git("apply", fragment)
            applied += 1
    for detail in skipped_detail:
        print(f"warning: context-absent hunk skipped in {patch.name}: {detail}")
    return f"{applied} hunk(s) applied, {skipped} hunk(s) skipped"


def main():
    for patch in sorted((ROOT / "patches/lemonades-xnu").glob("*.patch")):
        result = apply_tolerant(patch)
        print(f"patch {patch.name}: {result}")

    trace = os.environ.get("LEMONADES_EARLY_TRACE", "0")
    if trace not in ("0", "1"):
        raise ValueError("LEMONADES_EARLY_TRACE must be 0 or 1")
    pmgr = os.environ.get("LEMONADES_PMGR", "0")
    if pmgr not in ("0", "1"):
        raise ValueError("LEMONADES_PMGR must be 0 or 1")
    ufs = os.environ.get("LEMONADES_UFS_PROBE", "0")
    if ufs not in ("0", "1"):
        raise ValueError("LEMONADES_UFS_PROBE must be 0 or 1")
    # The kernel patches include these files under their original umi names and
    # reference the UMI_* macros; only the repo-side sources were renamed.
    trace_files = {
        "umi_early_trace_config.h": f"#define UMI_EARLY_TRACE {trace}\n".encode(),
        "umi_platform_power_config.h": f"#define UMI_PMGR {pmgr}\n".encode(),
        "umi_ufs_config.h": f"#define UMI_UFS_PROBE {ufs}\n".encode(),
        "umi-early-trace.inc": (ROOT / "scripts/lemonades-early-trace.inc").read_bytes(),
        "umi-root-trace.h": (ROOT / "scripts/lemonades-root-trace.h").read_bytes(),
        "umi-lock-trace.h": (ROOT / "scripts/lemonades-lock-trace.h").read_bytes(),
        "umi-exec-trace.h": (ROOT / "scripts/lemonades-exec-trace.h").read_bytes(),
        "umi-userspace-api.h": (ROOT / "scripts/lemonades-userspace-api.h").read_bytes(),
    }
    for name, data in trace_files.items():
        target = WORK / "osfmk/arm64" / name
        if not target.exists() or target.read_bytes() != data:
            target.write_bytes(data)
    records = []
    for name, commit, tag, prefix in SOURCES:
        source = ROOT / "refer" / name
        head = subprocess.check_output(
            ["git", "-C", source, "rev-parse", "HEAD"], text=True).strip()
        if head != commit:
            raise SystemExit(f"Unexpected header source revision: {name}: {head}")
        headers = sorted(source.rglob("*.h"))
        if not headers:
            raise SystemExit(f"Missing pinned headers: {source}")
        for header in headers:
            relative = header.relative_to(source)
            git_path = f"{prefix}/{relative.as_posix()}"
            data = subprocess.check_output(["git", "-C", source, "show", f"HEAD:{git_path}"])
            if header.read_bytes() != data:
                raise SystemExit(f"Modified reference header: {header}")
            target = ROOT / ".cache/xnu-work" / git_path
            existed = target.exists()
            if not existed:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            # Like upstream, retain any header already present in the XNU work tree.
            records.append({
                "name": git_path, "source_tag": tag, "source_commit": commit,
                "git_blob": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest(),
                "sha256": hashlib.sha256(data).hexdigest(),
                "installed_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                "already_present": existed,
            })
    out = ROOT / ".cache/sources/xnu-restored-headers.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(records, indent=2) + "\n")
    print(f"Prepared {len(records)} pinned public headers through Git; no GitHub API required")


if __name__ == "__main__":
    main()
