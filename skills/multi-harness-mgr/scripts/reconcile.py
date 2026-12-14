#!/usr/bin/env python3
"""Observe what is actually installed -> observed.yaml (cached per CLI version).

For each target: is the CLI on PATH, its version, `--help` probes (to unlock verified:false commands),
and installed items per kind from list commands / config files.
A kind whose list source failed is omitted -> plan.py skips drift checks for it (never guesses).

usage: reconcile.py [--out observed.yaml] [--target T ...] [--refresh]
"""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import lib  # noqa: E402


def run(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return 124, ""


def parse(parser, text, spec):
    if parser == "json-names":
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("plugins") or data.get("servers") or data.get("items") or list(data)
        # Claude Code returns ids like "name@marketplace"; ownership uses the bare plugin name
        return sorted({str((d.get("name") or d.get("id")) if isinstance(d, dict) else d).split("@")[0] for d in data})
    if parser == "json-keys":
        data = json.loads(text)
        data = data.get("plugins", data) if isinstance(data, dict) else data
        return sorted(data if isinstance(data, dict) else [d.get("id") for d in data])
    if parser == "config-keys":
        cur = json.loads(text) if text.strip().startswith("{") else lib.yaml.safe_load(text)
        for k in spec.get("path", []):
            cur = (cur or {}).get(k, {})
        return sorted(cur or {})
    if parser == "name-colon":
        # "jira: npx -y jira-mcp - ✓ Connected"; ignores prose like "No MCP servers configured."
        import re
        return sorted({m.group(1) for m in re.finditer(r"^([A-Za-z0-9_.-]+):\s", text, re.M)})
    if parser == "line-first-token":
        out = []
        for line in text.splitlines():
            tok = line.strip().split()
            if tok and not tok[0].endswith(":") and tok[0][0].isalnum():
                out.append(tok[0].split("@")[0])
        return sorted(set(out))
    raise ValueError(parser)


def observe_target(name, spec, ctx):
    if spec.get("delegated"):
        return {"available": True, "delegated": True}
    binary = spec["version"].split()[0]
    if not shutil.which(binary):
        return {"available": False}
    rc, ver = run(spec["version"])
    obs = {"available": True, "version": ver.strip().splitlines()[0] if ver.strip() else None, "items": {}, "probe": ""}
    for p in spec.get("probe", []):
        _, out = run(p)
        obs["probe"] += "\n" + out
    for src in spec.get("list", []):
        try:
            if "cmd" in src:
                rc, out = run(src["cmd"])
                if rc != 0:
                    continue
            else:
                f = Path(lib.fill(src["file"], ctx))
                if not f.exists():
                    obs["items"].setdefault(src["kind"], [])
                    continue
                out = f.read_text(encoding="utf-8")
            obs["items"].setdefault(src["kind"], [])
            obs["items"][src["kind"]] = sorted(set(obs["items"][src["kind"]]) | set(parse(src["parser"], out, src)))
        except (ValueError, json.JSONDecodeError, AttributeError):
            continue  # unknown output format -> leave kind unobserved
    return obs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="observed.yaml")
    ap.add_argument("--target", action="append")
    ap.add_argument("--refresh", action="store_true", help="ignore probe cache")
    a = ap.parse_args()
    caps = lib.load_caps()
    ctx = {"home": lib.home()}
    cache_f = lib.state_dir() / "probe-cache.json"
    cache = json.loads(cache_f.read_text()) if cache_f.exists() and not a.refresh else {}
    out = {"observedAt": lib.now(), "targets": {}}
    for t, spec in caps["targets"].items():
        if a.target and t not in a.target:
            continue
        obs = observe_target(t, spec, ctx)
        if obs.get("version"):
            key = f"{t}@{obs['version']}"
            if key in cache:
                obs["probe"] = cache[key]          # help text only changes with the CLI version
            else:
                cache[key] = obs.get("probe", "")
        out["targets"][t] = obs
    # APM view
    lockf = Path(lib.fill(caps["apm"]["list"]["file"], ctx))
    out["apm"] = {"available": bool(shutil.which("apm")),
                  "lock": lib.load_yaml(lockf, {}) if lockf.exists() else None}
    cache_f.write_text(json.dumps(cache))
    lib.dump_yaml(out, a.out)
    for t, o in out["targets"].items():
        items = ", ".join(f"{k}:{len(v)}" for k, v in (o.get("items") or {}).items())
        print(f"{t:12} {'ok ' if o.get('available') else '-- '} {o.get('version') or ''} {items}")


if __name__ == "__main__":
    main()
