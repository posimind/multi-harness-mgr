#!/usr/bin/env python3
"""Diff intent x lock x observed x resolved -> plan.json (+ short table). Executes nothing.

Per (package, target):
  intent present + not installed            -> install   (adopt if observed but unmanaged; needs confirm)
  intent present + installed + tree changed -> update (version bump, native update cmd) | reinstall (content-only / no update cmd)
  intent present + installed + missing      -> repair    (drift: observed says gone)
  intent present + method changed           -> migrate   (uninstall old way, install new way)
  intent absent  + installed                -> uninstall | release (shared component: drop ownership only)
  not in intent  + installed                -> orphan (report) | uninstall with --prune
Method choice: native-cli > native-config > apm > bridge (lsp->mcp) > interactive > unsupported.
Marketplace add/refresh deduped per (target, marketplace); APM changes batched into one apm.yml write + sync.

usage: plan.py --intent I --lock L --resolved R [--observed O] [--out plan.json] [--prune] [--trust-unverified]
"""
import argparse
import json
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import lib  # noqa: E402

DEFAULT_ORCA = ["claude-code", "codex"]


class Planner:
    def __init__(self, intent, lock, resolved, observed, caps, prune=False, trust=False):
        self.intent, self.lock, self.res, self.obs, self.caps = intent, lock, resolved, observed, caps
        self.prune, self.trust = prune, trust
        self.items, self.global_steps, self.gids = [], [], set()
        self.apm_entries = json.loads(json.dumps((lock.get("apm") or {}).get("entries") or {}))
        self.apm_updates, self.apm_uninstalls = [], []
        self.lockp = lock.get("packages") or {}
        self.intent_ids = {p["id"] for p in intent["packages"]}
        self.pending = {}  # (target, kind, name) -> package installing it earlier in this same plan

    # ---------- helpers ----------
    def gstep(self, sid, step):
        if sid not in self.gids:
            self.gids.add(sid)
            self.global_steps.append({"id": sid, **step})
        return sid

    def probed(self, target, cmd):
        if self.trust:
            return True
        probe = ((self.obs.get("targets") or {}).get(target) or {}).get("probe") or ""
        words = [w for w in shlex.split(cmd)[1:3] if not w.startswith("{")]
        return bool(probe) and all(w in probe for w in words)

    def observed_has(self, target, kind, name):
        t = (self.obs.get("targets") or {}).get(target)
        if not t or not t.get("available") or kind not in (t.get("items") or {}):
            return None  # unknown -> no drift decision
        return name in t["items"][kind]

    def ctx(self, pkg, r, target, kind, method):
        src = pkg.get("source") or {}
        ctx = {"home": lib.home(), "scope": self.intent["scope"], "name": src.get("plugin") or pkg["id"],
               "marketplace": src.get("marketplace", ""), "plugin_src": (r or {}).get("srcPath") or src.get("git") or "",
               "mkt_source": ((self.intent.get("marketplaces") or {}).get(src.get("marketplace"), {}) or {}).get("source", "")}
        m, l = pkg.get("mcp"), pkg.get("lsp")
        if l:
            exts = l.get("extensions") or {}
            ctx.update(lsp_name=l["name"], lsp_command=l["command"], lsp_args=l.get("args", []),
                       lsp_argv=[l["command"]] + l.get("args", []), lsp_exts_map=exts, lsp_exts_list=list(exts))
        if method == "bridge":
            b = self.caps["lspBridge"]
            lspcmd = " ".join([l["command"]] + l.get("args", []))
            bargs = [a.replace("{lsp_command}", lspcmd) for a in b["args"]]
            m = {"name": lib.fill(b["mcpName"], ctx), "command": b["command"], "args": bargs}
        if m:
            ctx.update(mcp_name=m["name"], mcp_command=m["command"], mcp_args=m.get("args", []),
                       mcp_argv=[m["command"]] + m.get("args", []),
                       mcp_cmdline=" ".join(shlex.quote(x) for x in [m["command"]] + m.get("args", [])),
                       env_names=m.get("env", []))
        return ctx

    def kind_spec(self, target, kind, pkg):
        tc = self.caps["targets"][target]
        if kind == "lsp" and target == "hermes" and pkg.get("lsp"):
            return tc["kinds"]["lsp"] if pkg["lsp"]["name"] in tc.get("builtinLsp", []) else tc["kinds"].get("lspCustom")
        return (tc.get("kinds") or {}).get(kind)

    def choose(self, pkg, r, target, kind):
        tc = self.caps["targets"][target]
        if tc.get("delegated"):
            return {"method": "delegated"}
        spec = self.kind_spec(target, kind, pkg)
        manifests = set(((r or {}).get("detected") or {}).get("manifests") or [])
        src = pkg.get("source") or {}
        interactive = None
        if spec:
            ok = True
            if kind == "plugin":
                ok = bool(manifests & set(spec.get("accepts", [])))
                if spec.get("marketplace") and "marketplace" not in src:
                    ok = False  # these CLIs install plugins only via a marketplace
            if ok and spec["method"] in ("native-cli", "native-config"):
                return {"method": spec["method"], "spec": spec}
            if ok and spec["method"] == "interactive":
                interactive = {"method": "interactive", "spec": spec}
        apm = self.caps["apm"]
        if target in apm["kinds"].get(kind, []) and (src.get("git") or src.get("marketplace") or kind in ("mcp", "lsp")):
            return {"method": "apm", "verified": target not in apm.get("unverifiedTargets", [])}
        # real LSP via APM beats an LSP-over-MCP bridge; bridge only where nothing else delivers LSP
        if kind == "lsp" and pkg.get("lsp") and (pkg["lsp"].get("bridge")
                                                or (self.intent.get("defaults") or {}).get("lspBridge")):
            mspec = (tc.get("kinds") or {}).get("mcp")
            if mspec and mspec["method"] in ("native-cli", "native-config"):
                return {"method": "bridge", "spec": mspec, "kindUsed": "mcp"}
        if interactive:
            return interactive
        return {"method": "unsupported", "reason": f"no native {kind} support and APM does not cover {target}"}

    def cmd_steps(self, target, cmds, verified, ctx, effect):
        steps = []
        for c in cmds or []:
            run = lib.fill(c, ctx)
            ok = verified or self.probed(target, run)
            steps.append({"type": "cmd", "target": target, "run": run, "verified": bool(ok), "effect": effect})
        return steps

    def install_steps(self, target, ch, ctx, kind, name):
        spec, m = ch.get("spec") or {}, ch["method"]
        kind_used = ch.get("kindUsed", kind)
        eff = {"target": target, "kind": kind_used, "name": name, "op": "add"}
        if m == "native-config":
            return [{"type": "config-set", "target": target, "file": lib.fill(spec["file"], ctx), "format": spec["format"],
                     "path": lib.fill(spec["path"], ctx), "value": lib.fill(spec["value"], ctx),
                     "verified": bool(spec.get("verified")) or self.trust, "effect": eff}]
        if m == "bridge" and spec.get("method") == "native-config":
            return self.install_steps(target, {"method": "native-config", "spec": spec}, ctx, "mcp", name)
        if m == "interactive":
            return [{"type": "interactive", "target": target, "note": lib.fill(spec["install"][0], ctx), "effect": eff}]
        verified = spec.get("verified", False) and (m != "bridge" or self.caps["lspBridge"]["verified"] or self.trust)
        return self.cmd_steps(target, spec.get("install"), verified, ctx, eff)

    def uninstall_steps(self, target, lt, ctx_name):
        kind = lt["kind"] if lt["method"] != "bridge" else "mcp"
        eff = {"target": target, "kind": kind, "name": ctx_name, "op": "remove"}
        spec = (self.caps["targets"].get(target, {}).get("kinds") or {}).get(kind) or {}
        uv = spec.get("uninstallVerified", spec.get("verified", True))
        if lt["method"] in ("native-config",) or (lt["method"] == "bridge" and lt.get("configEdits")):
            return [{"type": "config-del", "target": target, "file": e["file"], "format": e["format"], "path": e["path"],
                     "verified": True, "effect": eff} for e in lt.get("configEdits", [])]
        if lt["method"] == "interactive":
            return [{"type": "interactive", "target": target, "note": c, "effect": eff} for c in lt.get("uninstallCmds", [])]
        return [{"type": "cmd", "target": target, "run": c, "verified": bool(uv) or self.probed(target, c), "effect": eff}
                for c in lt.get("uninstallCmds", [])]

    def uninstall_template(self, target, ch, ctx, kind):
        spec = ch.get("spec") or {}
        if ch["method"] in ("native-config",) or (ch["method"] == "bridge" and spec.get("method") == "native-config"):
            return [], [{"file": lib.fill(spec["file"], ctx), "format": spec["format"], "path": lib.fill(spec["path"], ctx)}]
        cmds = [lib.fill(c, ctx) for c in spec.get("uninstall") or []]
        return cmds, []

    def deployed(self, kind, ch, ctx, r, name):
        if ch["method"] == "bridge":
            return [{"kind": "mcp", "name": ctx["mcp_name"]}]
        if kind == "plugin" and ch["method"] != "apm":
            return [{"kind": "plugin", "name": name}]
        comps = ((r or {}).get("detected") or {}).get("components") or []
        return [{"kind": c["kind"], "name": c["name"]} for c in comps] or [{"kind": kind, "name": name}]

    def owners(self, target, dep, exclude):
        out = [p for p in [self.pending.get((target, dep["kind"], dep["name"]))] if p and p != exclude]
        for pid, lp in self.lockp.items():
            if pid == exclude:
                continue
            lt = (lp.get("targets") or {}).get(target)
            if lt and any(d == dep for d in lt.get("deployed", [])):
                out.append(pid)
        return out

    # ---------- main ----------
    def run(self):
        orca = (self.intent.get("orca") or {}).get("delegatesTo") or DEFAULT_ORCA
        for pkg in self.intent["packages"]:
            self.plan_package(pkg, orca)
        for pid, lp in self.lockp.items():
            if pid not in self.intent_ids:
                for t in lp.get("targets", {}):
                    if self.prune:
                        self.plan_target({"id": pid, "source": lp.get("source") or {}, "targets": {}}, None, t, "absent", lp, False)
                    else:
                        self.items.append({"package": pid, "target": t, "action": "orphan", "steps": [],
                                           "note": "in lock but not in intent (use --prune to remove)"})
        self.plan_apm()
        self.plan_marketplace_removal()
        return self.result()

    def plan_package(self, pkg, orca):
        pid = pkg["id"]
        lp = self.lockp.get(pid) or {}
        r = (self.res.get("packages") or {}).get(pid)
        desired = lib.desired_targets(pkg, self.intent)
        implicit = set()
        if desired.get("orca-bot") == "present":
            for t in orca:
                if desired.get(t) == "absent":
                    self.items.append({"package": pid, "target": "orca-bot", "action": "blocked", "steps": [],
                                       "note": f"orca-bot delegates to {t}, but {t} is absent"})
                    desired["orca-bot"] = "conflict"
                elif t not in desired:
                    desired[t] = "present"
                    implicit.add(t)
        for t, lt in (lp.get("targets") or {}).items():
            if t not in desired:
                desired[t] = "absent" if lt.get("implicit") or self.prune else None
        for t, d in desired.items():
            if d == "conflict":
                continue
            self.plan_target(pkg, r, t, d, lp, t in implicit)

    def plan_target(self, pkg, r, target, d, lp, implicit):
        pid = pkg["id"]
        lt = (lp.get("targets") or {}).get(target)
        item = {"package": pid, "target": target, "steps": [], "dependsOn": []}
        if d is None:
            self.items.append({**item, "action": "orphan", "note": "target dropped from intent (use --prune or mark absent)"})
            return
        if d == "absent":
            return self.plan_remove(pkg, target, lt, item)
        if (self.res.get("errors") or {}).get(pid) or r is None:
            self.items.append({**item, "action": "blocked", "note": "resolve failed: " + str((self.res.get("errors") or {}).get(pid))})
            return
        kind = pkg.get("kind") if pkg.get("kind") not in (None, "auto") else r["detected"]["kind"]
        ch = self.choose(pkg, r, target, kind)
        if ch["method"] == "unsupported":
            self.items.append({**item, "action": "unsupported", "note": ch["reason"]})
            return
        ctx = self.ctx(pkg, r, target, kind, ch["method"])
        name = ctx.get("mcp_name") if ch["method"] == "bridge" or kind == "mcp" else ctx.get("lsp_name") if kind == "lsp" else ctx["name"]
        if kind == "skill":
            name = next((c["name"] for c in r["detected"]["components"] if c["kind"] == "skill"), name)
            ctx["name"] = name
        snap = {"version": r.get("version"), "commit": r.get("commit"), "treeSha": r.get("treeSha"), "ref": r.get("ref")}
        item.update(method=ch["method"], kind=kind, pkgLock=self.pkg_lock(pkg, r, lp))

        if ch["method"] == "delegated":
            item.update(action="skip" if lt else "install", note="delegates to " + ", ".join(
                (self.intent.get("orca") or {}).get("delegatesTo") or DEFAULT_ORCA))
            item["lockAfter"] = {"method": "delegated", "kind": kind, "status": "installed", "deployed": [],
                                 "installedAs": snap, "delegatesTo": (self.intent.get("orca") or {}).get("delegatesTo") or DEFAULT_ORCA}
            self.items.append(item)
            return

        overlay_step = None
        fixes = [f for f in lp.get("findings", []) if f.get("status") == "fixed" and f.get("patch")
                 and target in f.get("targets", [])]
        if fixes:
            if ch["method"] in ("native-cli", "interactive") and "{plugin_src}" in json.dumps((ch.get("spec") or {}).get("install")):
                dest = str(lib.state_dir() / "overlay" / pid / str(r.get("treeSha"))[:12])
                overlay_step = {"type": "overlay", "target": target, "package": pid, "upstream": r.get("srcPath"),
                                "dest": dest, "patches": [f["patch"] for f in fixes], "findings": [f["id"] for f in fixes],
                                "verified": True}
                ctx["plugin_src"] = dest
            else:
                item["warning"] = f"fixes {[f['id'] for f in fixes]} cannot be applied via {ch['method']} install"

        deployed = self.deployed(kind, ch, ctx, r, name)
        uninst_cmds, cfg_edits = self.uninstall_template(target, ch, ctx, kind)
        after = {"method": ch["method"], "kind": kind, "status": "installed", "deployed": deployed, "installedAs": snap,
                 "installCmds": [], "uninstallCmds": uninst_cmds}
        if cfg_edits:
            after["configEdits"] = cfg_edits
        if implicit:
            after["implicit"] = True
        if ch["method"] == "native-cli" and kind == "plugin" and (ch["spec"].get("marketplace")):
            after.update(marketplace=ctx["marketplace"], installedName=f"{ctx['name']}@{ctx['marketplace']}")

        # conflict: another package already owns the same component name on this target
        if not lt:
            clash = [(dp, o) for dp in deployed if dp["kind"] != "plugin" for o in self.owners(target, dp, pid)]
            same_def = all(self.same_definition(o, pkg, target) for _, o in clash)
            if clash and not same_def:
                self.items.append({**item, "action": "blocked",
                                   "note": f"{clash[0][0]['kind']} '{clash[0][0]['name']}' already owned by {clash[0][1]}"})
                return
            if clash and same_def:
                # shared identical component: co-own without reinstalling
                item.update(action="co-own", note=f"shares {clash[0][0]['name']} with {clash[0][1]}", lockAfter=after)
                self.items.append(item)
                return

        obs = self.observed_has(target, deployed[0]["kind"], deployed[0]["name"]) if ch["method"] != "apm" else None
        if lt and lt["method"] != ch["method"]:
            action, note = "migrate", f"{lt['method']} -> {ch['method']}"
        elif lt and lt.get("status") == "pending-interactive":
            action, note = ("confirm-pending", "observed after manual step") if obs else ("pending", lt.get("pendingNote", ""))
        elif lt and obs is False:
            action, note = "repair", "drift: recorded as installed but not observed"
        elif lt:
            old = lt.get("installedAs") or {}
            if old.get("treeSha") == snap["treeSha"] and old.get("treeSha"):
                action, note = "skip", "up-to-date"
            elif lib.policy_of(pkg, self.intent) == "manual":
                action, note = "update-available", f"{old.get('version')} -> {snap['version']} (policy=manual)"
            elif old.get("version") and snap["version"] and old.get("version") != snap["version"]:
                action, note = "update", f"{old.get('version')} -> {snap['version']}"
            else:
                action, note = "reinstall", "content changed, same version"
        elif obs:
            action, note = "adopt", "already present but unmanaged; re-install to take ownership"
            item["confirm"] = [f"adopt:{pid}@{target}"]
        else:
            action, note = "install", ""
        item.update(action=action, note=note, lockAfter=after)
        if action in ("install", "adopt"):
            for dp in deployed:
                self.pending.setdefault((target, dp["kind"], dp["name"]), pid)
        if action in ("skip", "update-available", "pending"):
            if action == "skip":
                item.pop("lockAfter")
            self.items.append(item)
            return

        # ---- steps
        if ch["method"] == "apm":
            if ch.get("verified") is False and not self.trust:
                item.update(action="blocked", note="APM target support unverified for " + target)
                self.items.append(item)
                return
            self.apm_set(pid, pkg, r, target, present=True)
            if action in ("update", "reinstall"):
                self.apm_updates.append(pid)
            item["dependsOn"].append("apm")
            self.items.append(item)
            return
        steps = []
        spec = ch.get("spec") or {}
        if action == "migrate":
            steps += self.uninstall_steps(target, lt, name)
            if lt["method"] == "apm":
                self.apm_set(pid, pkg, r, target, present=False)
                item["dependsOn"].append("apm")
        mk = spec.get("marketplace") if ch["method"] == "native-cli" and kind == "plugin" else None
        if mk:
            reg = any(m["target"] == target and m["name"] == ctx["marketplace"] for m in self.lock.get("marketplaces", []))
            if not reg:
                item["dependsOn"].append(self.gstep(f"mkt-add:{target}:{ctx['marketplace']}", {
                    "type": "cmd", "target": target, "run": lib.fill(mk["add"], ctx), "verified": True,
                    "marketplace": {"target": target, "name": ctx["marketplace"], "source": ctx["mkt_source"]}}))
            elif action in ("update", "reinstall", "repair") and mk.get("refresh"):
                run = lib.fill(mk["refresh"], ctx)
                if mk.get("refreshVerified", True) or self.probed(target, run):
                    item["dependsOn"].append(self.gstep(f"mkt-refresh:{target}:{ctx['marketplace']}",
                                                        {"type": "cmd", "target": target, "run": run, "verified": True}))
        if action == "update" and spec.get("update"):
            steps += self.cmd_steps(target, spec["update"], spec.get("verified", False), ctx,
                                    {"target": target, "kind": deployed[0]["kind"], "name": name, "op": "add"})
        elif action in ("update", "reinstall") and ch["method"] == "native-cli" and spec.get("update") is None \
                and spec.get("install", [""])[0].startswith("codex plugin add"):
            steps += self.install_steps(target, ch, ctx, kind, name)      # codex: add again == reinstall
        elif action in ("update", "reinstall") and ch["method"] in ("native-cli", "bridge", "interactive") and not (
                ch["method"] == "bridge" and spec.get("method") == "native-config"):
            steps += self.uninstall_steps(target, lt, name) + self.install_steps(target, ch, ctx, kind, name)
        else:
            steps += self.install_steps(target, ch, ctx, kind, name)
        if overlay_step:
            steps = [overlay_step] + steps
            item["lockAfter"]["patches"] = overlay_step["findings"]
        if any(s["type"] == "interactive" for s in steps):
            item["lockAfter"]["status"] = "pending-interactive"
            item["lockAfter"]["pendingNote"] = next(s["note"] for s in steps if s["type"] == "interactive")
        item["lockAfter"]["installCmds"] = [s["run"] for s in steps if s["type"] == "cmd" and s["effect"]["op"] == "add"]
        unverified = [s.get("run") or s.get("file") for s in steps if not s.get("verified", True)]
        if unverified:
            item.update(action="blocked", note="unverified: " + "; ".join(unverified) + " (run reconcile to probe, or --trust-unverified)")
        item["steps"] = steps
        self.items.append(item)

    def same_definition(self, other_pid, pkg, target):
        other = next((p for p in self.intent["packages"] if p["id"] == other_pid), None)
        if not other:
            return False
        return (other.get("mcp"), other.get("lsp")) == (pkg.get("mcp"), pkg.get("lsp")) and (pkg.get("mcp") or pkg.get("lsp"))

    def plan_remove(self, pkg, target, lt, item):
        pid = pkg["id"]
        if not lt:
            self.items.append({**item, "action": "skip", "note": "absent and not installed"})
            return
        item.update(method=lt["method"], kind=lt["kind"], lockAfter=None)
        shared = [(d, o) for d in lt.get("deployed", []) if d["kind"] != "plugin" for o in self.owners(target, d, pid)
                  if not self.removing(o, target)]
        if lt["method"] == "delegated":
            item.update(action="uninstall", note="stop delegating; implicit targets removed if no longer required")
        elif shared:
            item.update(action="release", note=f"{shared[0][0]['name']} still used by {shared[0][1]}; ownership dropped only")
        elif lt["method"] == "apm":
            self.apm_set(pid, pkg, None, target, present=False)
            item.update(action="uninstall", note="via apm.yml targets")
            item["dependsOn"].append("apm")
        else:
            name = lt.get("installedName", "").split("@")[0] or lt["deployed"][0]["name"]
            item.update(action="uninstall", steps=self.uninstall_steps(target, lt, name))
            if lt["method"] == "interactive":
                item["note"] = "manual step in TUI"
            unv = [s["run"] for s in item["steps"] if not s.get("verified", True)]
            if unv:
                item.update(action="blocked", note="unverified: " + "; ".join(unv) + " (probe or --trust-unverified)")
        keep = (self.lockp.get(pid) or {}).get("keepOnRemove") or pkg.get("keepOnRemove")
        if keep and item["action"] == "uninstall":
            item["confirm"] = [f"remove:{pid}"]
            item["note"] = (item.get("note", "") + f" keepOnRemove={keep} (left untouched)").strip()
        self.items.append(item)

    def removing(self, pid, target):
        p = next((x for x in self.intent["packages"] if x["id"] == pid), None)
        if p is None:
            return self.prune
        return lib.desired_targets(p, self.intent).get(target) == "absent"

    # ---------- APM ----------
    def apm_set(self, pid, pkg, r, target, present):
        e = self.apm_entries.get(pid)
        if present:
            if e is None:
                src = pkg.get("source") or {}
                if pkg.get("mcp") or pkg.get("lsp"):
                    sec = "mcp" if pkg.get("mcp") else "lsp"
                    e = {"section": sec, "def": pkg.get(sec), "targets": [], "ref": None, "id": pkg[sec]["name"]}
                else:
                    url, sub = (r or {}).get("url") or src.get("git"), (r or {}).get("subdir") or src.get("subdir")
                    e = {"section": "apm", "url": url, "subdir": sub, "ref": (r or {}).get("ref") or src.get("ref"),
                         "targets": [], "id": url + (("/" + sub) if sub else "")}
                self.apm_entries[pid] = e
            tname = self.caps["apm"]["targetName"][target]
            if tname not in e["targets"]:
                e["targets"] = sorted(e["targets"] + [tname])
            if r and e.get("section") == "apm" and r.get("ref") != e.get("ref"):
                e["ref"] = r.get("ref")
        elif e:
            tname = self.caps["apm"]["targetName"][target]
            e["targets"] = [x for x in e["targets"] if x != tname]

    def plan_apm(self):
        before = (self.lock.get("apm") or {}).get("entries") or {}
        after = {k: v for k, v in self.apm_entries.items() if v["targets"]}
        apm = self.caps["apm"]
        for pid in sorted(set(before) - set(after)):
            self.gstep(f"apm-uninstall:{pid}", {"type": "cmd", "target": "apm", "verified": True, "group": "apm",
                                               "run": lib.fill(apm["uninstall"], {"apm_pkg": before[pid]["id"]})})
        if after != {k: v for k, v in before.items() if k in after} or set(after) - set(before):
            self.gstep("apm-write", {"type": "apm-write", "target": "apm", "group": "apm",
                                     "manifest": lib.fill(apm["manifest"], {"home": lib.home()}),
                                     "before": before, "after": after, "verified": True})
            self.gstep("apm-dry-run", {"type": "cmd", "target": "apm", "run": apm["dryRun"], "verified": True, "group": "apm",
                                       "guard": "abort if output deploys to a target not listed in entries"})
            for c in apm["sync"]:
                self.gstep("apm-sync", {"type": "cmd", "target": "apm", "run": c, "verified": True, "group": "apm"})
        for pid in sorted(set(self.apm_updates)):
            if pid in after and after[pid] == before.get(pid):
                self.gstep(f"apm-update:{pid}", {"type": "cmd", "target": "apm", "verified": True, "group": "apm",
                                                "run": lib.fill(apm["update"], {"apm_pkg": after[pid]["id"]})})
        self.apm_after = after

    def plan_marketplace_removal(self):
        removed = {(i["package"], i["target"]) for i in self.items if i["action"] in ("uninstall", "release")}
        users = {}
        for pid, lp in self.lockp.items():
            for t, lt in (lp.get("targets") or {}).items():
                if lt.get("marketplace") and (pid, t) not in removed:
                    users.setdefault((t, lt["marketplace"]), []).append(pid)
        for i in self.items:
            la = i.get("lockAfter") or {}
            if la.get("marketplace"):
                users.setdefault((i["target"], la["marketplace"]), []).append(i["package"])
        for m in self.lock.get("marketplaces", []):
            key = (m["target"], m["name"])
            if not users.get(key) and any(i["target"] == m["target"] for i in self.items if (i["package"], i["target"]) in removed):
                spec = self.caps["targets"][m["target"]]["kinds"]["plugin"]["marketplace"]
                self.gstep(f"mkt-remove:{m['target']}:{m['name']}", {
                    "type": "cmd", "target": m["target"], "verified": True, "phase": "last",
                    "run": lib.fill(spec["remove"], {"marketplace": m["name"]}),
                    "confirm": f"marketplace-remove:{m['name']}@{m['target']}",
                    "note": "no packages left from this marketplace" + (
                        "; WARNING: also removes any plugin installed from it outside this tool" if spec.get("removeCascades") else ""),
                    "marketplaceRemove": {"target": m["target"], "name": m["name"]}})

    def pkg_lock(self, pkg, r, lp):
        out = {"source": pkg.get("source") or {k: pkg[k] for k in ("mcp", "lsp") if pkg.get(k)},
               "resolved": {k: r.get(k) for k in ("version", "commit", "treeSha", "ref")},
               "detected": r.get("detected"), "srcPath": r.get("srcPath")}
        if pkg.get("keepOnRemove"):
            out["keepOnRemove"] = pkg["keepOnRemove"]
        if lp.get("resolved") and lp["resolved"].get("treeSha") != r.get("treeSha"):
            out["previous"] = lp["resolved"]
        if lp.get("findings"):
            out["findings"] = lp["findings"]
        return out

    def result(self):
        counts = {}
        for i in self.items:
            counts[i["action"]] = counts.get(i["action"], 0) + 1
        return {"createdAt": lib.now(), "scope": self.intent["scope"], "global": self.global_steps,
                "items": self.items, "apmAfter": getattr(self, "apm_after", {}), "counts": counts}


def table(plan):
    rows = [f"{'package':20} {'target':12} {'action':15} {'method':13} note"]
    for i in plan["items"]:
        if i["action"] == "skip":
            continue
        rows.append(f"{i['package'][:20]:20} {i['target']:12} {i['action']:15} {str(i.get('method') or ''):13} {i.get('note', '')}"
                    + (f"  [confirm: {', '.join(i['confirm'])}]" if i.get("confirm") else ""))
    for g in plan["global"]:
        rows.append(f"{'(global)':20} {g['target']:12} {g['id'].split(':')[0]:15} {'':13} {g.get('run', '')}"
                    + (f"  [confirm: {g['confirm']}]" if g.get("confirm") else ""))
    skipped = sum(1 for i in plan["items"] if i["action"] == "skip")
    rows.append(f"-- {skipped} up-to-date/no-op hidden; counts={plan['counts']}")
    return "\n".join(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--intent", required=True)
    ap.add_argument("--lock", required=True)
    ap.add_argument("--resolved", required=True)
    ap.add_argument("--observed")
    ap.add_argument("--out", default="plan.json")
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--trust-unverified", action="store_true")
    a = ap.parse_args()
    intent = lib.load_yaml(a.intent)
    lock = lib.load_yaml(a.lock) or lib.empty_lock(intent["scope"])
    plan = Planner(intent, lock, lib.load_yaml(a.resolved, {}), lib.load_yaml(a.observed, {}) if a.observed else {},
                   lib.load_caps(), a.prune, a.trust_unverified).run()
    Path(a.out).write_text(json.dumps(plan, indent=1, ensure_ascii=False))
    print(table(plan))


if __name__ == "__main__":
    main()
