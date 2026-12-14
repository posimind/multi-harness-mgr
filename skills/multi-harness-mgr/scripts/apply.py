#!/usr/bin/env python3
"""Execute plan.json, then update the lock and append history. Stops an item at its first failing step.

Phases: marketplace add/refresh -> uninstall/release -> APM batch -> install/update/... -> marketplace remove.
Items/steps needing confirmation run only with --confirm TOKEN (repeatable) or --confirm all.
Interactive steps (e.g. Kimi /plugins) are not automated: item recorded as pending-interactive.

usage: apply.py --plan plan.json --lock L [--history history.jsonl] [--confirm T ...] [--fake observed.yaml] [--dry-run]
  --fake: do not run commands; simulate their effects on the given observed.yaml (tests / rehearsal).
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import lib  # noqa: E402

PHASE1 = {"uninstall", "release"}
NOOP = {"skip", "orphan", "unsupported", "blocked", "update-available", "pending"}


class Runner:
    def __init__(self, fake=None, dry=False):
        self.fake, self.dry, self.log = fake, dry, []
        self.obs = lib.load_yaml(fake, {"targets": {}}) if fake else None

    def cmd(self, step):
        self.log.append(step["run"])
        if self.dry:
            print("  DRY", step["run"])
            return True, ""
        if self.fake is not None:
            fail = (self.obs.get("failCommands") or [])
            if any(f in step["run"] for f in fail):
                return False, "simulated failure"
            self.effect(step.get("effect"))
            return True, ""
        r = subprocess.run(step["run"], shell=True, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return False, (r.stderr or r.stdout)[-800:]
        return True, r.stdout[-400:]

    def effect(self, eff):
        if not eff or self.obs is None:
            return
        t = self.obs.setdefault("targets", {}).setdefault(eff["target"], {"available": True, "items": {}})
        items = t.setdefault("items", {}).setdefault(eff["kind"], [])
        if eff["op"] == "add" and eff["name"] not in items:
            items.append(eff["name"])
        if eff["op"] == "remove" and eff["name"] in items:
            items.remove(eff["name"])

    def save(self):
        if self.fake and not self.dry:
            lib.dump_yaml(self.obs, self.fake)


def run_step(step, runner):
    t = step["type"]
    if t == "cmd":
        return runner.cmd(step)
    if t == "config-set":
        if not runner.dry:
            lib.config_set(step["file"], step["format"], step["path"], step["value"])
            runner.effect(step.get("effect"))
        return True, ""
    if t == "config-del":
        if not runner.dry:
            lib.config_del(step["file"], step["format"], step["path"])
            runner.effect(step.get("effect"))
        return True, ""
    if t == "apm-write":
        if not runner.dry:
            write_apm(step)
        return True, ""
    if t == "interactive":
        return None, step["note"]
    if t == "overlay":
        if runner.dry:
            return True, ""
        import overlay
        failed = overlay.build(step["upstream"], step["dest"], step["patches"])
        if failed:
            return False, "patch no longer applies (finding reopened): " + ", ".join(failed)
        return True, ""
    return False, f"unknown step type {t}"


APM_DIR_HINTS = {"claude": [".claude/"], "codex": [".codex/"], "copilot": [".copilot/", ".github/"],
                 "antigravity": [".agent/", ".gemini/antigravity"], "opencode": [".opencode/", "/opencode/"],
                 "hermes": [".hermes/"]}


def dry_run_guard(output, entries):
    """Stop before `apm install -g` if the dry-run would write into a harness no owned entry targets.
    Heuristic on paths in the output; entries the user added by hand can trigger it too (then confirm manually)."""
    allowed = {t for e in entries.values() for t in e["targets"]}
    hits = [t for t, hints in APM_DIR_HINTS.items() if t not in allowed and any(h in output for h in hints)]
    if hits:
        return False, f"apm dry-run would deploy to {hits}, not in owned entries {sorted(allowed)}; aborting sync"
    return True, output


def apm_identity(sec, e):
    return (sec, e.get("git", "") + "/" + (e.get("path") or "")) if sec == "apm" else (sec, e.get("name"))


def apm_render(e):
    if e["section"] == "apm":
        d = {"git": e["url"], "ref": e.get("ref"), "targets": e["targets"]}
        if e.get("subdir"):
            d["path"] = e["subdir"]
        return {k: v for k, v in d.items() if v is not None}
    return {**e["def"], "targets": e["targets"]}


def write_apm(step):
    """Replace only the entries this tool owns; leave the user's own apm.yml entries untouched."""
    path = Path(step["manifest"])
    doc = lib.load_yaml(path, None) or {"name": "multi-harness-mgr", "version": "0.0.0", "dependencies": {}}
    deps = doc.setdefault("dependencies", {})
    owned = {apm_identity(e["section"], apm_render(e)) for e in step["before"].values()} | \
            {apm_identity(e["section"], apm_render(e)) for e in step["after"].values()}
    for sec in ("apm", "mcp", "lsp"):
        cur = [x for x in (deps.get(sec) or []) if not (isinstance(x, dict) and apm_identity(sec, x) in owned)]
        cur += [apm_render(e) for e in step["after"].values() if e["section"] == sec]
        if cur:
            deps[sec] = cur
        else:
            deps.pop(sec, None)
    lib.dump_yaml(doc, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=True)
    ap.add_argument("--lock", required=True)
    ap.add_argument("--history", default=None)
    ap.add_argument("--observed", help="for recording tool versions in the lock")
    ap.add_argument("--confirm", action="append", default=[])
    ap.add_argument("--fake")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    plan = json.loads(Path(a.plan).read_text())
    lock = lib.load_yaml(a.lock) or lib.empty_lock(plan["scope"])
    hist = a.history or str(Path(a.lock).with_name("history.jsonl"))
    runner = Runner(a.fake, a.dry_run)
    confirmed = lambda tok: "all" in a.confirm or tok in a.confirm  # noqa: E731
    failed_globals, results = set(), {"ok": 0, "failed": 0, "pending": 0, "needs-confirm": 0}

    def hist_ev(**kw):
        if not a.dry_run:
            lib.history_append(hist, {"at": lib.now(), **kw})

    def run_global(g):
        if g.get("confirm") and not confirmed(g["confirm"]):
            results["needs-confirm"] += 1
            print(f"  ? {g['id']}: needs --confirm {g['confirm']}")
            failed_globals.add(g["id"])
            return
        ok, out = run_step(g, runner)
        if ok and g["id"] == "apm-dry-run":
            ok, out = dry_run_guard(out, plan.get("apmAfter") or {})
        print(f"  {'+' if ok else '!'} {g['id']}  {g.get('run', '')}")
        if not ok:
            failed_globals.add(g["id"])
            print("    " + out.strip()[-300:])
        if ok and g.get("marketplace") and not a.dry_run:
            lock["marketplaces"].append(g["marketplace"])
        if ok and g.get("marketplaceRemove") and not a.dry_run:
            mr = g["marketplaceRemove"]
            lock["marketplaces"] = [m for m in lock["marketplaces"] if not (m["target"] == mr["target"] and m["name"] == mr["name"])]
        act = g["id"].split(":")[0]
        hist_ev(action={"mkt-add": "marketplace-add", "mkt-remove": "marketplace-remove"}.get(act, "apm-sync"),
                package="*", target=g["target"], result="ok" if ok else "failed", cmds=[g.get("run", g["type"])])

    def run_item(i):
        if i["action"] in NOOP:
            return
        if any(not confirmed(c) for c in i.get("confirm", [])):
            results["needs-confirm"] += 1
            print(f"  ? {i['package']}@{i['target']} {i['action']}: needs --confirm {' '.join(i['confirm'])}")
            return
        deps = [d for d in i.get("dependsOn", []) if d in failed_globals or (d == "apm" and apm_failed[0])]
        ok, out, pending = True, "", False
        if deps:
            ok, out = False, f"dependency failed: {deps}"
        else:
            for s in i["steps"]:
                ok, out = run_step(s, runner)
                if ok is None:  # interactive
                    pending, ok = True, True
                    break
                if not ok:
                    break
        mark = "~" if pending else "+" if ok else "!"
        print(f"  {mark} {i['package']}@{i['target']} {i['action']} {i.get('note', '')}")
        if not ok:
            print("    " + out.strip()[-300:])
        results["pending" if pending else "ok" if ok else "failed"] += 1
        if a.dry_run:
            return
        pl = lock["packages"]
        if ok:
            if i.get("lockAfter") is None and i["action"] in PHASE1 | {"uninstall"}:
                lp = pl.get(i["package"])
                if lp:
                    lp["targets"].pop(i["target"], None)
                    if not lp["targets"]:
                        pl.pop(i["package"])
            elif i.get("lockAfter"):
                lp = pl.setdefault(i["package"], {"targets": {}})
                # findings are owned by the lock (may have been reopened earlier in this run)
                lp.update({k: v for k, v in (i.get("pkgLock") or {}).items() if v is not None and k != "findings"})
                if "findings" not in lp and (i.get("pkgLock") or {}).get("findings"):
                    lp["findings"] = i["pkgLock"]["findings"]
                lp["targets"][i["target"]] = {**i["lockAfter"], "updatedAt": lib.now()}
        if not ok and "patch no longer applies" in out:
            lp = pl.get(i["package"]) or {}
            for f in lp.get("findings", []):
                if any(f.get("patch") == s.get("patches", [None])[0] or f["id"] in s.get("findings", [])
                       for s in i["steps"] if s["type"] == "overlay"):
                    f["status"] = "open"
        if not ok and i["action"] == "install":
            lp = pl.setdefault(i["package"], {"targets": {}, **{k: v for k, v in (i.get("pkgLock") or {}).items() if v is not None}})
            lp["targets"][i["target"]] = {**i["lockAfter"], "status": "failed", "updatedAt": lib.now()}
        amap = {"release": "uninstall", "migrate": "reinstall", "repair": "reinstall", "co-own": "adopt",
                "confirm-pending": "install"}
        hist_ev(action=amap.get(i["action"], i["action"]),
                package=i["package"], target=i["target"], method=i.get("method") or "",
                result="pending" if pending else "ok" if ok else "failed",
                to=((i.get("lockAfter") or {}).get("installedAs") or {}).get("version"),
                cmds=[s.get("run") or s["type"] for s in i["steps"]], note=i.get("note", "") or i["action"])

    apm_failed = [False]
    items = plan["items"]
    print("phase 1: marketplaces")
    for g in plan["global"]:
        if g.get("group") != "apm" and g.get("phase") != "last":
            run_global(g)
    print("phase 2: removals")
    for i in items:
        if i["action"] in PHASE1 and "apm" not in i.get("dependsOn", []):
            run_item(i)
    print("phase 3: apm")
    for g in plan["global"]:
        if g.get("group") == "apm":
            run_global(g)
            if g["id"] in failed_globals:
                apm_failed[0] = True
                break
    if not apm_failed[0] and not a.dry_run and any(g.get("group") == "apm" for g in plan["global"]):
        lock.setdefault("apm", {})["entries"] = plan["apmAfter"]
        lock["apm"]["manifest"] = next((g["manifest"] for g in plan["global"] if g["type"] == "apm-write"),
                                       lock["apm"].get("manifest", ""))
    print("phase 4: installs/updates")
    for i in items:
        if i["action"] not in PHASE1 or "apm" in i.get("dependsOn", []):
            run_item(i)
    print("phase 5: cleanup")
    for g in plan["global"]:
        if g.get("phase") == "last":
            run_global(g)

    if not a.dry_run:
        lock["updatedAt"] = lib.now()
        if a.observed:
            obs = lib.load_yaml(a.observed, {})
            lock["tools"] = {t: o.get("version") for t, o in (obs.get("targets") or {}).items() if o.get("version")}
        lib.dump_yaml(lock, a.lock)
    runner.save()
    print(f"done: {results}")
    sys.exit(1 if results["failed"] else 0)


if __name__ == "__main__":
    main()
