#!/usr/bin/env python3
"""End-to-end lifecycle scenarios with local git fixtures and a fake CLI runner (no agent CLIs needed).

run: python3 tests/test_scenarios.py        (exit 0 = all pass)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
S = ROOT / "scripts"
TMP = Path(tempfile.mkdtemp(prefix="multi-harness-mgr-test-"))
ENV = {**os.environ, "MULTI_HARNESS_MGR_HOME": str(TMP / "home"), "MULTI_HARNESS_MGR_STATE": str(TMP / "state"),
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
W = TMP / "work"
INTENT, LOCK, RES, OBS, PLAN, HIST = (W / n for n in
    ("harness.yaml", "harness.lock.yaml", "resolved.yaml", "observed.yaml", "plan.json", "history.jsonl"))
PASS, FAIL = [], []


def sh(args, cwd=None, check=True):
    r = subprocess.run(args, cwd=cwd, env=ENV, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{args}\n{r.stdout}\n{r.stderr}")
    return r


def write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def commit(repo, msg):
    sh(["git", "add", "-A"], cwd=repo)
    sh(["git", "commit", "-qm", msg], cwd=repo)


# ---------------- fixtures ----------------
def make_repos():
    mk = TMP / "repos" / "team-tools"
    write(mk / ".claude-plugin/marketplace.json", json.dumps({"name": "team-tools", "plugins": [
        {"name": "code-review", "source": "./plugins/code-review"},
        {"name": "jira-tools", "source": "./plugins/jira-tools"}]}))
    cr = mk / "plugins/code-review"
    write(cr / ".claude-plugin/plugin.json", json.dumps({"name": "code-review", "version": "1.0.0"}))
    write(cr / ".codex-plugin/plugin.json", json.dumps({"name": "code-review", "version": "1.0.0"}))
    write(cr / "skills/review/SKILL.md", "---\nname: review\n---\nUse the Bash tool to run tests.\n")
    write(cr / ".mcp.json", json.dumps({"mcpServers": {"bitbucket": {"command": "npx", "args": ["bb-mcp"]}}}))
    jt = mk / "plugins/jira-tools"
    write(jt / ".claude-plugin/plugin.json", json.dumps({"name": "jira-tools", "version": "0.1.0"}))
    write(jt / "skills/jira/SKILL.md", "---\nname: jira\n---\nbody\n")
    sh(["git", "init", "-q", "-b", "main"], cwd=mk)
    sh(["git", "config", "uploadpack.allowFilter", "true"], cwd=mk)
    commit(mk, "init")
    sk = TMP / "repos" / "skills"
    write(sk / "skills/pdf-helper/SKILL.md", "---\nname: pdf-helper\n---\nline1\nline2\nline3\n")
    sh(["git", "init", "-q", "-b", "main"], cwd=sk)
    sh(["git", "config", "uploadpack.allowFilter", "true"], cwd=sk)
    commit(sk, "init")
    return mk, sk


def base_observed():
    probe = {"copilot-cli": "plugin skill mcp add remove update uninstall marketplace",
             "kimi-code": "mcp add remove", "codex": "plugin mcp add remove marketplace upgrade"}
    return {"targets": {t: {"available": True, "version": "1.0", "probe": probe.get(t, ""), "items": {}}
                        for t in ["claude-code", "codex", "copilot-cli", "antigravity", "kimi-code", "opencode", "hermes"]}}


# ---------------- harness ----------------
def cycle(intent, confirm=(), prune=False, trust=False, expect_apply_ok=True):
    write(INTENT, yaml.safe_dump(intent, sort_keys=False))
    v = sh([sys.executable, S / "validate.py", "--intent", INTENT], check=False)
    assert v.returncode == 0, v.stdout
    sh([sys.executable, S / "resolve.py", "--intent", INTENT, "--lock", LOCK, "--out", RES])
    args = [sys.executable, S / "plan.py", "--intent", INTENT, "--lock", LOCK, "--resolved", RES,
            "--observed", OBS, "--out", PLAN]
    if prune:
        args.append("--prune")
    if trust:
        args.append("--trust-unverified")
    table = sh(args).stdout
    plan = json.loads(PLAN.read_text())
    ap = [sys.executable, S / "apply.py", "--plan", PLAN, "--lock", LOCK, "--history", HIST, "--fake", OBS]
    for c in confirm:
        ap += ["--confirm", c]
    r = sh(ap, check=False)
    if expect_apply_ok:
        assert r.returncode == 0, r.stdout + r.stderr
    v = sh([sys.executable, S / "validate.py", "--intent", INTENT, "--lock", LOCK, "--history", HIST], check=False)
    assert v.returncode == 0, "validate failed:\n" + v.stdout
    return plan, table, r.stdout


def act(plan, pkg, target):
    return next((i for i in plan["items"] if i["package"] == pkg and i["target"] == target), {})


def gids(plan):
    return [g["id"] for g in plan["global"]]


def lock():
    return yaml.safe_load(LOCK.read_text())


def apm_yml():
    return yaml.safe_load((TMP / "home/.apm/apm.yml").read_text())


def scenario(name):
    def deco(fn):
        def run():
            try:
                fn()
                PASS.append(name)
                print(f"PASS {name}")
            except Exception as e:  # noqa: BLE001
                FAIL.append(name)
                print(f"FAIL {name}: {e}")
                raise
        return run
    return deco


# ---------------- scenarios ----------------
MK, SK = None, None
I = {}


@scenario("S1 first install: marketplace plugin -> 8 targets + orca implicit delegates")
def s1():
    I.update({"schemaVersion": 1, "scope": "user",
              "marketplaces": {"team-tools": {"source": f"file://{MK}", "ref": "main"}},
              "orca": {"delegatesTo": ["claude-code", "codex"]},
              "packages": [
                  {"id": "code-review", "source": {"marketplace": "team-tools", "plugin": "code-review"},
                   "targets": ["claude-code", "codex", "copilot-cli", "antigravity", "kimi-code", "opencode", "hermes", "orca-bot"]},
                  {"id": "jira-tools", "source": {"marketplace": "team-tools", "plugin": "jira-tools"}, "targets": ["orca-bot"]}]})
    plan, table, out = cycle(I)
    a = lambda t: act(plan, "code-review", t)  # noqa: E731
    assert a("claude-code")["action"] == "install" and a("claude-code")["method"] == "native-cli"
    assert a("codex")["method"] == "native-cli"            # has .codex-plugin
    assert a("copilot-cli")["method"] == "native-cli"      # reads .claude-plugin
    assert a("antigravity")["method"] == "apm"             # no agy manifest -> fallback
    assert a("opencode")["method"] == "apm"
    assert a("kimi-code")["action"] == "unsupported"
    assert a("hermes")["action"] == "blocked"              # APM hermes target unverified
    assert a("orca-bot")["method"] == "delegated"
    j = act(plan, "jira-tools", "codex")
    assert j["method"] == "apm" and lock()["packages"]["jira-tools"]["targets"]["codex"]["implicit"]
    assert sorted(g for g in gids(plan) if g.startswith("mkt-add")) == [
        "mkt-add:claude-code:team-tools", "mkt-add:codex:team-tools", "mkt-add:copilot-cli:team-tools"]
    deps = apm_yml()["dependencies"]["apm"]
    assert {tuple(d["targets"]) for d in deps} == {("antigravity", "opencode"), ("codex",)}, deps
    print(table)


@scenario("S2 idempotent re-run: no steps")
def s2():
    plan, _, _ = cycle(I)
    acts = {i["action"] for i in plan["items"]}
    assert acts <= {"skip", "unsupported", "blocked"}, acts
    assert plan["global"] == [], plan["global"]


@scenario("S3 single skill (git subdir): copilot native, claude/codex via APM")
def s3():
    I["packages"].append({"id": "pdf-helper", "source": {"git": f"file://{SK}", "ref": "main", "subdir": "skills/pdf-helper"},
                          "targets": ["copilot-cli", "claude-code", "codex"]})
    plan, _, _ = cycle(I)
    assert act(plan, "pdf-helper", "copilot-cli")["method"] == "native-cli"
    assert act(plan, "pdf-helper", "claude-code")["method"] == "apm"
    e = lock()["apm"]["entries"]["pdf-helper"]
    assert e["targets"] == ["claude", "codex"], e


@scenario("S4 single MCP inline + identical MCP from a second package (co-own)")
def s4():
    mcp = {"name": "jira", "command": "npx", "args": ["-y", "jira-mcp"], "env": ["JIRA_TOKEN"]}
    I["packages"] += [{"id": "jira-mcp", "mcp": mcp, "targets": ["claude-code", "codex", "opencode", "kimi-code"]},
                      {"id": "jira-mcp-dup", "mcp": dict(mcp), "targets": ["claude-code"]}]
    plan, _, _ = cycle(I)
    assert act(plan, "jira-mcp", "opencode")["method"] == "native-config"
    assert act(plan, "jira-mcp", "kimi-code")["method"] == "native-cli"     # probed -> allowed
    oc = json.loads((TMP / "home/.config/opencode/opencode.json").read_text())
    assert oc["mcp"]["jira"]["command"] == ["npx", "-y", "jira-mcp"]
    # planned in the same run as its twin: co-owned, no second `claude mcp add jira`
    dup = act(plan, "jira-mcp-dup", "claude-code")
    assert dup["action"] == "co-own" and dup["steps"] == [], dup
    plan2, _, _ = cycle(I)
    assert act(plan2, "jira-mcp-dup", "claude-code")["action"] == "skip"


@scenario("S5 single LSP: apm (claude), config (copilot/opencode), builtin CLI (hermes), MCP bridge (codex)")
def s5():
    I["packages"].append({"id": "clangd", "lsp": {"name": "clangd", "command": "clangd", "args": ["--background-index"],
                                                  "extensions": {".c": "c", ".cpp": "cpp"}, "bridge": True},
                          "targets": ["claude-code", "copilot-cli", "opencode", "hermes", "codex"]})
    plan, _, _ = cycle(I)
    m = {t: act(plan, "clangd", t).get("method") for t in ["claude-code", "copilot-cli", "opencode", "hermes", "codex"]}
    assert m == {"claude-code": "apm", "copilot-cli": "native-config", "opencode": "native-config",
                 "hermes": "native-cli", "codex": "bridge"}, m
    cp = json.loads((TMP / "home/.copilot/lsp-config.json").read_text())
    assert cp["lspServers"]["clangd"]["extensionToLanguage"] == {".c": "c", ".cpp": "cpp"}
    assert "lsp" in apm_yml()["dependencies"]


@scenario("S6 version bump: refresh once per marketplace, in-place where supported, apm update")
def s6():
    p = MK / "plugins/code-review/.claude-plugin/plugin.json"
    p.write_text(json.dumps({"name": "code-review", "version": "1.1.0"}))
    commit(MK, "bump")
    plan, _, _ = cycle(I)
    c = act(plan, "code-review", "claude-code")
    assert c["action"] == "update" and c["steps"][0]["run"].startswith("claude plugin update"), c
    x = act(plan, "code-review", "codex")
    assert x["action"] == "update" and x["steps"][0]["run"].startswith("codex plugin add")
    assert "mkt-refresh:claude-code:team-tools" in gids(plan) and "mkt-refresh:codex:team-tools" in gids(plan)
    assert sum(g.startswith("mkt-refresh:claude-code") for g in gids(plan)) == 1
    assert "apm-update:code-review" in gids(plan)
    # jira-tools unchanged tree -> no work even though marketplace repo moved
    assert act(plan, "jira-tools", "claude-code")["action"] == "skip"
    assert lock()["packages"]["code-review"]["previous"]["version"] == "1.0.0"


@scenario("S7 content-only change (same version) -> reinstall, not in-place")
def s7():
    write(MK / "plugins/code-review/skills/review/SKILL.md", "---\nname: review\n---\nRun tests.\n")
    commit(MK, "content")
    plan, _, _ = cycle(I)
    c = act(plan, "code-review", "claude-code")
    runs = [s["run"] for s in c["steps"]]
    assert c["action"] == "reinstall" and runs[0].startswith("claude plugin uninstall") and runs[1].startswith("claude plugin install"), runs


@scenario("S8 add one target to an APM package: entry widened, nothing else touched")
def s8():
    next(p for p in I["packages"] if p["id"] == "pdf-helper")["targets"].append("antigravity")
    plan, _, _ = cycle(I)
    work = [i for i in plan["items"] if i["action"] not in ("skip", "unsupported", "blocked")]
    assert [(i["package"], i["target"]) for i in work] == [("pdf-helper", "antigravity")], work
    assert gids(plan) == ["apm-write", "apm-dry-run", "apm-sync"], gids(plan)
    assert lock()["apm"]["entries"]["pdf-helper"]["targets"] == ["antigravity", "claude", "codex"]


@scenario("S9 remove one target (native + apm narrowing); marketplace removal waits for confirm")
def s9():
    cr = next(p for p in I["packages"] if p["id"] == "code-review")
    cr["targets"] = {t: "present" for t in cr["targets"]}
    cr["targets"]["codex"] = "absent"
    cr["targets"]["orca-bot"] = "absent"      # orca delegates to codex -> must go too (validator enforces)
    ph = next(p for p in I["packages"] if p["id"] == "pdf-helper")
    ph["targets"] = {"copilot-cli": "present", "claude-code": "absent", "codex": "present", "antigravity": "present"}
    plan, _, out = cycle(I)
    assert act(plan, "code-review", "codex")["action"] == "uninstall"
    assert act(plan, "pdf-helper", "claude-code")["action"] == "uninstall"
    assert lock()["apm"]["entries"]["pdf-helper"]["targets"] == ["antigravity", "codex"]
    # codex still has jira-tools (apm) but no native plugin from team-tools -> removal proposed, not run
    assert "mkt-remove:codex:team-tools" in gids(plan)
    assert any(m["target"] == "codex" for m in lock()["marketplaces"]), "removed without confirm"
    assert "codex" not in lock()["packages"]["code-review"]["targets"]


@scenario("S10 remove whole package + stop orca delegation (implicit targets removed)")
def s10():
    next(p for p in I["packages"] if p["id"] == "code-review")["ensure"] = "absent"
    next(p for p in I["packages"] if p["id"] == "jira-tools")["targets"] = {"orca-bot": "absent"}
    plan, _, out = cycle(I, confirm=["all"])
    assert "code-review" not in lock()["packages"]
    assert "jira-tools" not in lock()["packages"], lock()["packages"].get("jira-tools")
    assert "apm-uninstall:code-review" in gids(plan)
    assert not [m for m in lock()["marketplaces"] if m["name"] == "team-tools"], lock()["marketplaces"]


@scenario("S11 remove one of two owners of a shared MCP -> release, no remove command on shared target")
def s11():
    next(p for p in I["packages"] if p["id"] == "jira-mcp")["ensure"] = "absent"
    plan, _, _ = cycle(I)
    rel = act(plan, "jira-mcp", "claude-code")
    assert rel["action"] == "release" and rel["steps"] == [], rel
    assert act(plan, "jira-mcp", "codex")["action"] == "uninstall"
    oc = json.loads((TMP / "home/.config/opencode/opencode.json").read_text())
    assert "jira" not in oc.get("mcp", {})
    assert "jira-mcp-dup" in lock()["packages"]


@scenario("S12 drift: removed outside the tool -> repair")
def s12():
    obs = yaml.safe_load(OBS.read_text())
    obs["targets"]["copilot-cli"]["items"]["skill"].remove("pdf-helper")
    OBS.write_text(yaml.safe_dump(obs))
    plan, _, _ = cycle(I)
    assert act(plan, "pdf-helper", "copilot-cli")["action"] == "repair"
    plan2, _, _ = cycle(I)
    assert act(plan2, "pdf-helper", "copilot-cli")["action"] == "skip"


@scenario("S13 compatibility patch survives update; conflicting upstream reopens finding")
def s13():
    st = TMP / "state"
    up = Path(lock()["packages"]["pdf-helper"]["srcPath"])
    edited = TMP / "edited"
    shutil.copytree(up, edited)
    (edited / "SKILL.md").write_text((up / "SKILL.md").read_text().replace("line1", "line1-fixed"))
    patch = sh([sys.executable, S / "overlay.py", "record", "--pkg", "pdf-helper", "--finding", "F1",
                "--upstream", up, "--edited", edited]).stdout.strip()
    lk = lock()
    lk["packages"]["pdf-helper"]["findings"] = [{"id": "F1", "rule": "wording", "targets": ["copilot-cli"],
                                                  "status": "fixed", "patch": patch}]
    LOCK.write_text(yaml.safe_dump(lk))
    write(SK / "skills/pdf-helper/SKILL.md", "---\nname: pdf-helper\n---\nline1\nline2\nline3 changed\n")
    commit(SK, "unrelated change")
    plan, _, _ = cycle(I)
    it = act(plan, "pdf-helper", "copilot-cli")
    assert it["steps"][0]["type"] == "overlay", it["steps"]
    ov = Path(it["steps"][0]["dest"]) / "SKILL.md"
    assert "line1-fixed" in ov.read_text() and "line3 changed" in ov.read_text()
    write(SK / "skills/pdf-helper/SKILL.md", "---\nname: pdf-helper\n---\nLINE ONE rewritten\nline2\n")
    commit(SK, "conflicting change")
    plan, _, out = cycle(I, expect_apply_ok=False)
    f = lock()["packages"]["pdf-helper"]["findings"][0]
    assert f["status"] == "open", f
    assert "patch no longer applies" in out


@scenario("S14 failing command: lock keeps old state, history records failure")
def s14():
    obs = yaml.safe_load(OBS.read_text())
    obs["failCommands"] = ["copilot skill add"]
    OBS.write_text(yaml.safe_dump(obs))
    lk = lock()
    lk["packages"]["pdf-helper"].pop("findings", None)
    LOCK.write_text(yaml.safe_dump(lk))
    before = lock()["packages"]["pdf-helper"]["targets"]["copilot-cli"]["installedAs"]
    plan, _, out = cycle(I, expect_apply_ok=False)
    assert lock()["packages"]["pdf-helper"]["targets"]["copilot-cli"]["installedAs"] == before
    last = [json.loads(l) for l in HIST.read_text().splitlines()][-5:]
    assert any(e["result"] == "failed" and e["target"] == "copilot-cli" for e in last)
    obs["failCommands"] = []
    OBS.write_text(yaml.safe_dump(obs))


def main():
    global MK, SK
    W.mkdir(parents=True)
    MK, SK = make_repos()
    OBS.write_text(yaml.safe_dump(base_observed()))
    for fn in [s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12, s13, s14]:
        try:
            fn()
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            break
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed  (workdir {TMP})")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
