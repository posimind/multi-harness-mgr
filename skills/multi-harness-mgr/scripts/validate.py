#!/usr/bin/env python3
"""Validate intent / lock / history against schemas + cross-file rules JSON Schema cannot express.

usage: validate.py [--intent I] [--lock L] [--history H]
"""
import argparse
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).parent))
import lib  # noqa: E402

S = lib.ROOT / "schemas"


def schema_errors(data, name):
    v = Draft202012Validator(json.loads((S / name).read_text()))
    return [f"{name}: /{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in v.iter_errors(data)]


def intent_rules(intent, caps):
    errs, seen = [], set()
    mk = intent.get("marketplaces") or {}
    for p in intent["packages"]:
        if p["id"] in seen:
            errs.append(f"intent: duplicate package id {p['id']}")
        seen.add(p["id"])
        src = p.get("source") or {}
        if src.get("marketplace") and src["marketplace"] not in mk:
            errs.append(f"intent: {p['id']} uses undefined marketplace {src['marketplace']}")
        d = lib.desired_targets(p, intent)
        if d.get("orca-bot") == "present":
            for t in (intent.get("orca") or {}).get("delegatesTo") or ["claude-code", "codex"]:
                if d.get(t) == "absent":
                    errs.append(f"intent: {p['id']} orca-bot present but delegate {t} absent")
    return errs


def lock_rules(lock, caps):
    errs = []
    regs = {(m["target"], m["name"]) for m in lock.get("marketplaces", [])}
    apm_targets = {}
    owners = {}
    for pid, lp in lock.get("packages", {}).items():
        for t, lt in lp["targets"].items():
            if lt.get("marketplace") and (t, lt["marketplace"]) not in regs:
                errs.append(f"lock: {pid}@{t} uses marketplace {lt['marketplace']} not registered for {t}")
            if lt["method"] == "apm":
                apm_targets.setdefault(pid, set()).add(caps["apm"]["targetName"][t])
            for d in lt.get("deployed", []):
                owners.setdefault((t, d["kind"], d["name"]), []).append(pid)
    entries = (lock.get("apm") or {}).get("entries") or {}
    for pid in set(entries) | set(apm_targets):
        if set(entries.get(pid, {}).get("targets", [])) != apm_targets.get(pid, set()):
            errs.append(f"lock: apm entry targets for {pid} {sorted(entries.get(pid, {}).get('targets', []))} "
                        f"!= targets installed via apm {sorted(apm_targets.get(pid, set()))}")
    info = [f"lock(info): {k[1]} '{k[2]}' on {k[0]} co-owned by {v}" for k, v in owners.items() if len(v) > 1]
    return errs, info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--intent")
    ap.add_argument("--lock")
    ap.add_argument("--history")
    a = ap.parse_args()
    caps = lib.load_caps()
    errs, info = [], []
    if a.intent:
        intent = lib.load_yaml(a.intent)
        errs += schema_errors(intent, "intent.schema.json") or intent_rules(intent, caps)
    if a.lock and Path(a.lock).exists():
        lock = lib.load_yaml(a.lock)
        se = schema_errors(lock, "lock.schema.json")
        errs += se
        if not se:
            e, i = lock_rules(lock, caps)
            errs += e
            info += i
    if a.history and Path(a.history).exists():
        for n, line in enumerate(Path(a.history).read_text().splitlines(), 1):
            errs += [f"history:{n} {e}" for e in schema_errors(json.loads(line), "history.schema.json")]
    for x in errs + info:
        print(x)
    print("OK" if not errs else f"{len(errs)} error(s)")
    sys.exit(1 if errs else 0)


if __name__ == "__main__":
    main()
