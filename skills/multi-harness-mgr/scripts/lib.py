"""Shared helpers for multi-harness-mgr scripts. Python 3.9+, needs pyyaml (jsonschema for validate)."""
import datetime as _dt
import json
import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ["orca-bot", "hermes", "claude-code", "antigravity", "codex", "copilot-cli", "opencode", "kimi-code"]


def home():
    return os.environ.get("MULTI_HARNESS_MGR_HOME", str(Path.home()))


def state_dir():
    d = Path(os.environ.get("MULTI_HARNESS_MGR_STATE", Path(home()) / ".multi-harness-mgr"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def now():
    return _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def load_yaml(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    return default if data is None else data


def dump_yaml(data, path=None):
    class D(yaml.SafeDumper):
        def ignore_aliases(self, _):
            return True
    text = yaml.dump(data, Dumper=D, allow_unicode=True, sort_keys=False, width=120)
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text, encoding="utf-8")
    return text


def load_caps(path=None):
    return load_yaml(path or ROOT / "capabilities.yaml")


def empty_lock(scope):
    return {"schemaVersion": 1, "scope": scope, "updatedAt": now(), "marketplaces": [],
            "apm": {"manifest": "", "entries": {}}, "packages": {}}


# ---------- templates ----------
_PH = re.compile(r"\{([a-z_]+)\}")


def fill(tpl, ctx):
    """Fill {placeholders}; '@name' strings become list/map values from ctx."""
    if isinstance(tpl, str):
        if tpl.startswith("@"):
            return ctx.get(tpl[1:])
        return _PH.sub(lambda m: str(ctx[m.group(1)]) if m.group(1) in ctx else m.group(0), tpl)
    if isinstance(tpl, list):
        return [fill(x, ctx) for x in tpl]
    if isinstance(tpl, dict):
        return {k: fill(v, ctx) for k, v in tpl.items()}
    return tpl


def unfilled(s):
    return _PH.findall(s) if isinstance(s, str) else []


# ---------- config file edits (native-config) ----------
def _read_cfg(path, fmt):
    p = Path(path)
    if not p.exists():
        return {}
    txt = p.read_text(encoding="utf-8")
    if not txt.strip():
        return {}
    return json.loads(txt) if fmt == "json" else (yaml.safe_load(txt) or {})


def _write_cfg(path, fmt, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        bak = p.with_suffix(p.suffix + ".multi-harness-mgr.bak")
        bak.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n" if fmt == "json" else dump_yaml(data),
                 encoding="utf-8")


def config_set(path, fmt, keypath, value):
    data = _read_cfg(path, fmt)
    cur = data
    for k in keypath[:-1]:
        cur = cur.setdefault(k, {})
    cur[keypath[-1]] = value
    _write_cfg(path, fmt, data)


def config_del(path, fmt, keypath):
    data = _read_cfg(path, fmt)
    cur = data
    for k in keypath[:-1]:
        if k not in cur:
            return False
        cur = cur[k]
    found = cur.pop(keypath[-1], None) is not None
    _write_cfg(path, fmt, data)
    return found


def config_get(path, fmt, keypath):
    cur = _read_cfg(path, fmt)
    for k in keypath:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


# ---------- intent normalisation ----------
def desired_targets(pkg, intent):
    """-> {target: 'present'|'absent'} with defaults applied."""
    t = pkg.get("targets")
    if t == "default":
        t = (intent.get("defaults") or {}).get("targets", [])
    if isinstance(t, list):
        t = {x: "present" for x in t}
    t = dict(t or {})
    if pkg.get("ensure") == "absent":
        t = {x: "absent" for x in t}
    return t


def policy_of(pkg, intent):
    return ((pkg.get("update") or {}).get("policy")
            or ((intent.get("defaults") or {}).get("update") or {}).get("policy") or "track-tag")


def history_append(path, event):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
