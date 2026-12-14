---
name: multi-harness-mgr
description: Manages extensions installed into agent harnesses, not the harnesses themselves: installs, updates and removes plugins, skills, MCP servers, LSP servers and hooks across Claude Code, Codex, Copilot CLI, Antigravity (agy), OpenCode, Kimi Code, Hermes and Orca bots from one desired-state file. Uses each harness's own CLI first and APM only where native install is unsupported. Use when the user asks to install, update, remove, sync or audit agent plugins/skills/MCP/LSP, add or drop a target agent, or check what is installed where.
---

# multi-harness-mgr

Desired state → plan → confirm → apply. Scripts do the deterministic work. You handle intent edits,
judgment calls, compatibility fixes, and summaries. **Do not read the lock or history files into context.**
Read the plan table instead.

## Files (user scope: `~/.multi-harness-mgr/`; project scope: repo root)

| file | who writes | read by LLM? |
|---|---|---|
| `harness.yaml` | you (from the user's request) | yes, it is small |
| `harness.lock.yaml` | `apply.py` only | no (use `plan.py` output) |
| `history.jsonl` | `apply.py` only | only when asked "what happened" (`tail`) |
| `capabilities.yaml` | maintainers | only to explain a decision |

Schemas: `schemas/intent.schema.json`, `schemas/lock.schema.json`, `schemas/history.schema.json`.

## Workflow

```bash
S=<skill-dir>/scripts; D=~/.multi-harness-mgr
python3 $S/validate.py  --intent $D/harness.yaml
python3 $S/resolve.py   --intent $D/harness.yaml --lock $D/harness.lock.yaml --out $D/resolved.yaml
python3 $S/reconcile.py --out $D/observed.yaml                       # cached per CLI version
python3 $S/plan.py      --intent $D/harness.yaml --lock $D/harness.lock.yaml \
                        --resolved $D/resolved.yaml --observed $D/observed.yaml --out $D/plan.json
# show the table to the user, get confirmation, then:
python3 $S/apply.py --plan $D/plan.json --lock $D/harness.lock.yaml --observed $D/observed.yaml [--confirm TOKEN ...]
python3 $S/validate.py --intent $D/harness.yaml --lock $D/harness.lock.yaml
```

Rehearse with `apply.py --dry-run` (prints commands) or `--fake observed.yaml` (simulates effects).

## Turning requests into intent edits

| user says | edit |
|---|---|
| "install X on all/these agents" | add a package; `targets: [..]` or `default` |
| "also put X on agy" | add the target to its list/map |
| "remove X from codex only" | `targets: {codex: absent, ...}` (map form) |
| "uninstall X" | `ensure: absent` (keep the entry so other machines remove it too) |
| "update everything" / "update X" | no edit; run the workflow (`resolve` detects changes) |
| "freeze X" | `update: {policy: pinned}` + a tag `ref` |

Never remove a package entry to uninstall it. A package missing from the intent becomes an **orphan**
(reported, not removed) unless the user explicitly asks for `--prune`.

## How plan.py decides (you explain, you don't re-decide)

- **Method per target:** native-cli > native-config > APM > LSP-over-MCP bridge > interactive > unsupported.
- **Plugins:**
  - Native only when the source has a manifest the target accepts.
  - Claude Code, Codex and Copilot install plugins only through a marketplace.
- **APM:**
  - All APM changes are batched: one `~/.apm/apm.yml` write (per-dependency `targets:`), then `--dry-run`, then `apm install -g`.
  - Narrowing an entry's `targets` removes that target's files.
  - An entry whose targets become empty is removed with `apm uninstall -g`.
- **Updates:**
  - Version bump: the CLI's update command (Codex: `plugin add` again).
  - Same version, new content: uninstall + install (avoids "already latest" no-ops).
  - Marketplace refresh runs once per (target, marketplace).
- **Shared components:**
  - Two packages providing the same MCP/LSP name are co-owned.
  - Removing one owner is a `release`: no remove command runs.
- **Orca bots:**
  - `orca-bot` makes its `delegatesTo` targets implicitly present.
  - Dropping orca removes implicit-only targets.
- **Drift:** recorded but not observed → `repair`; observed but unmanaged → `adopt` (needs confirm).

## Confirmations (always ask; pass tokens only after the user agrees)

- `adopt:<pkg>@<target>`: take over something installed outside this tool.
- `remove:<pkg>`: package declares `keepOnRemove` data. Those paths are never deleted; say so.
- `marketplace-remove:<name>@<target>`: last package from that marketplace removed. For Claude Code this
  cascades to any plugin from that marketplace installed by hand.
- `apply.py` aborts the APM sync if the `apm install -g --dry-run` output writes into a harness directory
  that no owned entry targets (for example `.claude/` when Claude Code was installed natively). Show the output and ask.

## Blocked items

- **`unverified: …`**: the command comes from capabilities marked `verified: false`. Run `reconcile.py`
  (its `--help` probes unlock commands whose subcommands appear) or confirm on the machine. Use
  `--trust-unverified` only if the user accepts the risk.
- **`interactive`** (Kimi plugins): tell the user the exact TUI step. The next run checks `installed.json`
  and turns `pending` into `confirm-pending`.
- **`resolve failed`**: usually auth or network to the git host. Report it and do not guess.

## Compatibility fixes (your judgment, recorded as patches)

1. Check package content for target-specific problems (Claude-only tool names, `${CLAUDE_PLUGIN_ROOT}`,
   hook event names, MCP config keys). Check only files changed since `previous`, and run the rules first.
2. Fix them in a copy, then
   `overlay.py record --pkg P --finding F1 --upstream <srcPath> --edited <copy>`.
3. Add a finding to the lock (`status: fixed`, `patch`, `targets`). Plan re-applies the patch on every
   update for path-installed targets. If a patch stops applying, the finding reopens and the install for
   that target fails. Re-fix it, never drop it silently.
4. Fixes cannot reach marketplace-installed targets. Plan prints a `warning` for those.

## Reporting back

Give the plan table (it already hides no-ops), what ran, what is blocked or pending and why, and any
confirm tokens still needed. Keep raw command output out of the reply unless something failed.

## Tests

`python3 tests/test_scenarios.py` runs 14 lifecycle scenarios with local git fixtures and a fake runner:
install, idempotent re-run, single skill/MCP/LSP, version and content updates, per-target add/remove,
full removal with marketplace cleanup, shared MCP release, drift repair, patch survival/conflict, and
command failure.
