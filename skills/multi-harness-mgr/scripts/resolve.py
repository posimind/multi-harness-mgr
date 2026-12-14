#!/usr/bin/env python3
"""Resolve package sources cheaply -> resolved.yaml

  git:          `git ls-remote` first. Same commit as lock -> reuse lock's detection (no fetch).
                Changed -> shallow, blobless fetch into the cache; treeSha = `git rev-parse <commit>:<subdir>`
                (changes only when files under the package dir change).
  marketplace:  resolve the marketplace repo the same way, read marketplace.json, locate plugin dir.
  local:        sha256 over files (no git needed).
  inline mcp/lsp (no source): kind from the inline block, treeSha = hash of the block.

usage: resolve.py --intent harness.yaml [--lock harness.lock.yaml] [--out resolved.yaml] [--package ID ...]
"""
import argparse
import hashlib
import re
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import lib  # noqa: E402


def sh(args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def ls_remote(url, ref):
    out = sh(["git", "ls-remote", url, ref or "HEAD"])
    lines = [l.split("\t") for l in out.splitlines() if l.strip()]
    if not lines:
        raise RuntimeError(f"ref {ref!r} not found in {url}")
    # prefer peeled tag (^{}) when present
    for sha, name in lines:
        if name.endswith("^{}"):
            return sha
    return lines[0][0]


def fetch(url, commit, key):
    repo = lib.state_dir() / "cache" / key
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        sh(["git", "init", "-q"], cwd=repo)
        sh(["git", "remote", "add", "origin", url], cwd=repo)
    try:
        sh(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo)
    except RuntimeError:
        sh(["git", "-c", "protocol.version=2", "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", commit], cwd=repo)
    return repo


def tree_files(repo, commit, subdir):
    args = ["git", "ls-tree", "-r", "--name-only", commit]
    if subdir:
        args += ["--", subdir.rstrip("/") + "/"]
    files = sh(args, cwd=repo).splitlines()
    pre = (subdir.rstrip("/") + "/") if subdir else ""
    return [f[len(pre):] for f in files]


def show(repo, commit, path):
    try:
        return sh(["git", "show", f"{commit}:{path}"], cwd=repo)
    except RuntimeError:
        return None


def materialize(repo, commit, subdir, key):
    """Export package dir for path-based installers (agy/hermes/overlay)."""
    dest = lib.state_dir() / "src" / key / commit[:12]
    if dest.exists():
        return dest
    dest.mkdir(parents=True)
    arch = subprocess.run(["git", "archive", "--format=tar", commit] + ([subdir] if subdir else []),
                          cwd=repo, capture_output=True, check=True).stdout
    strip = len(Path(subdir).parts) if subdir else 0
    subprocess.run(["tar", "-x", "-C", str(dest)] + ([f"--strip-components={strip}"] if strip else []),
                   input=arch, check=True)
    return dest


def detect(files, read, caps, default_name="skill"):
    manifests = [name for name, spec in caps["manifestPatterns"].items() if any(f in files for f in spec["files"])]
    comps, exec_code = [], False
    for f in files:
        parts = f.split("/")
        if parts[-1] == "SKILL.md":
            fm = re.search(r"^name:\s*([\w.-]+)", (read(f) or "").split("\n---", 1)[0], re.M)
            comps.append({"kind": "skill", "name": fm.group(1) if fm else parts[-2] if len(parts) > 1 else default_name})
        elif len(parts) == 2 and parts[0] == "agents" and f.endswith(".md"):
            comps.append({"kind": "agent", "name": parts[1][:-3]})
        elif parts[-1] in ("hooks.json",):
            comps.append({"kind": "hook", "name": "/".join(parts[:-1]) or "hooks"})
            exec_code = True
        elif f.endswith((".sh", ".py", ".js")) and parts[0] in ("scripts", "hooks", "bin"):
            exec_code = True
    for f, kind in ((".mcp.json", "mcp"), (".lsp.json", "lsp")):
        if f in files:
            try:
                data = json.loads(read(f) or "{}")
                names = (data.get("mcpServers") or data.get("lspServers") or data)
                for n in names:
                    comps.append({"kind": kind, "name": n})
                if kind == "mcp" and any("command" in v for v in names.values() if isinstance(v, dict)):
                    exec_code = True
            except (json.JSONDecodeError, AttributeError):
                comps.append({"kind": kind, "name": "?"})
    plugin_like = any(m.endswith("plugin") for m in manifests)
    kinds = {c["kind"] for c in comps}
    kind = ("plugin" if plugin_like else "skill" if kinds == {"skill"} or ("skill" in kinds and len(kinds - {"agent"}) == 1)
            else "mcp" if kinds == {"mcp"} else "lsp" if kinds == {"lsp"} else "hook" if kinds == {"hook"} else "plugin")
    version = None
    for mf in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "plugin.json"):
        if mf in files:
            try:
                version = json.loads(read(mf) or "{}").get("version")
            except json.JSONDecodeError:
                pass
            if version:
                break
    return {"kind": kind, "manifests": manifests, "components": comps, "executesCode": exec_code}, version


def hash_dir(d):
    h = hashlib.sha256()
    for p in sorted(Path(d).rglob("*")):
        if p.is_file() and ".git" not in p.parts:
            h.update(str(p.relative_to(d)).encode())
            h.update(p.read_bytes())
    return "sha256:" + h.hexdigest()


def resolve_git(url, ref, subdir, key, locked, caps, deep):
    commit = ls_remote(url, ref)
    if locked and locked.get("resolved", {}).get("commit") == commit and not deep:
        r = dict(locked["resolved"])
        return {"changed": False, **r, "detected": locked.get("detected"), "srcPath": locked.get("srcPath")}
    repo = fetch(url, commit, key)
    tree = sh(["git", "rev-parse", f"{commit}:{subdir}" if subdir else f"{commit}^{{tree}}"], cwd=repo).strip()
    files = tree_files(repo, commit, subdir)
    pre = (subdir.rstrip("/") + "/") if subdir else ""
    det, version = detect(files, lambda f: show(repo, commit, pre + f), caps, Path(subdir or key).name)
    src = materialize(repo, commit, subdir, key)
    changed = not locked or locked.get("resolved", {}).get("treeSha") != tree
    return {"changed": changed, "version": version, "commit": commit, "treeSha": tree, "ref": ref,
            "detected": det, "srcPath": str(src)}


def find_plugin_dir(mkt_json, plugin):
    for p in mkt_json.get("plugins", []):
        if p.get("name") == plugin or p.get("id") == plugin:
            src = p.get("source")
            if isinstance(src, dict):
                src = src.get("path") or src.get("url")
            return (src or "").lstrip("./").rstrip("/"), p.get("version")
    raise RuntimeError(f"plugin {plugin!r} not in marketplace")


def resolve_pkg(pkg, intent, lock, caps, deep=False):
    locked = (lock.get("packages") or {}).get(pkg["id"])
    src = pkg.get("source")
    if not src:
        block = {"mcp": pkg.get("mcp"), "lsp": pkg.get("lsp")}
        tree = "sha256:" + hashlib.sha256(json.dumps(block, sort_keys=True).encode()).hexdigest()
        kind = "mcp" if pkg.get("mcp") else "lsp"
        name = (pkg.get("mcp") or pkg.get("lsp"))["name"]
        return {"changed": not locked or locked["resolved"].get("treeSha") != tree, "version": None, "commit": None,
                "treeSha": tree, "ref": None,
                "detected": {"kind": kind, "manifests": [], "components": [{"kind": kind, "name": name}],
                             "executesCode": kind == "mcp"}}
    if "local" in src:
        d = Path(src["local"]).expanduser()
        files = [str(p.relative_to(d)) for p in d.rglob("*") if p.is_file() and ".git" not in p.parts]
        det, version = detect(files, lambda f: (d / f).read_text(encoding="utf-8", errors="replace"), caps, d.name)
        tree = hash_dir(d)
        return {"changed": not locked or locked["resolved"].get("treeSha") != tree, "version": version,
                "commit": None, "treeSha": tree, "ref": None, "detected": det, "srcPath": str(d), "url": str(d)}
    if "git" in src:
        r = resolve_git(src["git"], src.get("ref"), src.get("subdir"), pkg["id"], locked, caps, deep)
        r["url"], r["subdir"] = src["git"], src.get("subdir")
        return r
    # marketplace
    mk = intent["marketplaces"][src["marketplace"]]
    url, ref = mk["source"], mk.get("ref")
    commit = ls_remote(url, ref)
    repo = fetch(url, commit, "mkt-" + src["marketplace"])
    raw = show(repo, commit, ".claude-plugin/marketplace.json") or show(repo, commit, ".agents/plugins/marketplace.json")
    if not raw:
        raise RuntimeError(f"marketplace.json not found in {url}")
    subdir, mver = find_plugin_dir(json.loads(raw), src["plugin"])
    tree = sh(["git", "rev-parse", f"{commit}:{subdir}"], cwd=repo).strip()
    if locked and locked.get("resolved", {}).get("treeSha") == tree and not deep:
        return {"changed": False, **locked["resolved"], "detected": locked.get("detected"),
                "srcPath": locked.get("srcPath"), "url": url, "subdir": subdir, "mktSource": url}
    files = tree_files(repo, commit, subdir)
    det, version = detect(files, lambda f: show(repo, commit, subdir + "/" + f), caps)
    srcp = materialize(repo, commit, subdir, pkg["id"])
    return {"changed": not locked or locked["resolved"].get("treeSha") != tree, "version": version or mver,
            "commit": commit, "treeSha": tree, "ref": ref, "detected": det, "srcPath": str(srcp),
            "url": url, "subdir": subdir, "mktSource": url}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--intent", required=True)
    ap.add_argument("--lock")
    ap.add_argument("--out", default="resolved.yaml")
    ap.add_argument("--package", action="append")
    ap.add_argument("--deep", action="store_true", help="re-detect even if commit unchanged")
    a = ap.parse_args()
    intent = lib.load_yaml(a.intent)
    lock = lib.load_yaml(a.lock, {}) if a.lock else {}
    caps = lib.load_caps()
    out, errors = {}, {}
    for pkg in intent["packages"]:
        if a.package and pkg["id"] not in a.package:
            continue
        if all(v == "absent" for v in lib.desired_targets(pkg, intent).values()):
            continue  # nothing to resolve for removals
        try:
            out[pkg["id"]] = resolve_pkg(pkg, intent, lock, caps, a.deep)
        except RuntimeError as e:
            errors[pkg["id"]] = str(e)
    lib.dump_yaml({"resolvedAt": lib.now(), "packages": out, "errors": errors}, a.out)
    for k, v in out.items():
        print(f"{k:24} {'CHANGED' if v['changed'] else 'same   '} v={v.get('version')} tree={str(v.get('treeSha'))[:12]}")
    for k, e in errors.items():
        print(f"{k:24} ERROR {e}")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
