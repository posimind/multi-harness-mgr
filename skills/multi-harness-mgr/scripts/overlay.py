#!/usr/bin/env python3
"""Compatibility fixes as patch files, re-applied on every new upstream version.

  record: diff an edited copy against upstream -> patches/<pkg>/<finding-id>.patch
  build:  copy upstream -> overlay dir, apply patches in order (dry-run first). A patch that no longer
          applies is reported so the finding can be reopened (never silently dropped).

usage:
  overlay.py record --pkg ID --finding F1 --upstream DIR --edited DIR
  overlay.py build  --pkg ID --upstream DIR --dest DIR --patch P [--patch P ...]
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import lib  # noqa: E402


def patch_dir(pkg):
    d = lib.state_dir() / "patches" / pkg
    d.mkdir(parents=True, exist_ok=True)
    return d


def record(pkg, finding, upstream, edited):
    r = subprocess.run(["diff", "-ruN", "--exclude=.git", ".", str(Path(edited).resolve())],
                       cwd=upstream, capture_output=True, text=True)
    if r.returncode not in (0, 1):
        raise RuntimeError(r.stderr)
    # normalise paths to a/ b/ so `patch -p1` works from the package root
    text = []
    for line in r.stdout.splitlines():
        if line.startswith("--- ./"):
            line = "--- a/" + line[6:]
        elif line.startswith("+++ "):
            rel = line[4:].split("\t")[0]
            rel = str(Path(rel).resolve().relative_to(Path(edited).resolve()))
            line = "+++ b/" + rel
        elif line.startswith("diff "):
            continue
        text.append(line)
    out = patch_dir(pkg) / f"{finding}.patch"
    out.write_text("\n".join(text) + "\n")
    return out


def build(upstream, dest, patches):
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(upstream, dest, ignore=shutil.ignore_patterns(".git"))
    failed = []
    for p in patches:
        args = ["patch", "-p1", "--forward", "--silent", "-i", str(p)]
        if subprocess.run(args + ["--dry-run"], cwd=dest, capture_output=True).returncode != 0:
            failed.append(str(p))
            continue
        subprocess.run(args, cwd=dest, check=True, capture_output=True)
    return failed


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--pkg", required=True)
    r.add_argument("--finding", required=True)
    r.add_argument("--upstream", required=True)
    r.add_argument("--edited", required=True)
    b = sub.add_parser("build")
    b.add_argument("--pkg", required=True)
    b.add_argument("--upstream", required=True)
    b.add_argument("--dest", required=True)
    b.add_argument("--patch", action="append", default=[])
    a = ap.parse_args()
    if a.cmd == "record":
        print(record(a.pkg, a.finding, a.upstream, a.edited))
    else:
        failed = build(a.upstream, a.dest, a.patch)
        for f in failed:
            print("FAILED", f)
        sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
