<h1 align="center">multi-harness-mgr</h1>

<p align="center">
  One desired-state file → plugins, skills, MCP and LSP servers installed, updated and removed across every coding-agent harness you use.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Claude%20Code-plugin-d97757.svg" alt="Claude Code plugin">
  <img src="https://img.shields.io/badge/python-3.9%2B%20%2B%20pyyaml-3776ab.svg" alt="Python">
</p>

<p align="center">
  <b>English</b> | <a href="README.ko.md">한국어</a>
</p>

---

## What is this?

A Claude Code plugin (one skill + scripts) that manages **extensions installed into agent harnesses**:
Claude Code, Codex, Copilot CLI, Antigravity (`agy`), OpenCode, Kimi Code, Hermes and Orca bots.

- **Native first.** Each target is installed with its own CLI (`claude plugin install`, `codex plugin add`,
  `copilot skill add`, `agy plugin install`, `hermes lsp install`, ...) or its documented config file.
- **APM as a per-target fallback.** Only targets without native support go through
  [APM](https://github.com/microsoft/apm). Each dependency gets its own `targets:` list, so APM never touches natively installed harnesses.
- **Declarative.** You edit `harness.yaml` (what should be where). The scripts diff it against the lock file and
  against what is actually installed, then plan install / update / reinstall / uninstall / repair per target.
- **Cheap to re-run.** `git ls-remote` + subtree SHA decide "changed or not". `--help` probes are cached per CLI
  version. The LLM reads a one-line-per-change plan table, not the lock or history.

## Install

```bash
claude plugin marketplace add posimind/multi-harness-mgr
claude plugin install multi-harness-mgr@posimind-tools
pip install pyyaml jsonschema
```

## Usage

Ask Claude in plain words, e.g. *"install code-review from team-tools on claude, codex and agy"*,
*"remove pdf-helper from codex only"*, *"update everything"*. The skill edits `~/.multi-harness-mgr/harness.yaml`,
shows the plan, asks for confirmation, then applies it.

```yaml
# ~/.multi-harness-mgr/harness.yaml
schemaVersion: 1
scope: user
marketplaces:
  team-tools: { source: "https://bitbucket.example.com/scm/ai/team-tools.git", ref: main }
packages:
  - id: code-review
    source: { marketplace: team-tools, plugin: code-review }
    targets: [claude-code, codex, copilot-cli, antigravity, opencode, orca-bot]
  - id: clangd
    lsp: { name: clangd, command: clangd, extensions: { ".c": c, ".cpp": cpp }, bridge: true }
    targets: [claude-code, copilot-cli, opencode, hermes, codex]
  - id: old-linter
    source: { marketplace: team-tools, plugin: old-linter }
    ensure: absent
    targets: default
```

See [`skills/multi-harness-mgr/SKILL.md`](skills/multi-harness-mgr/SKILL.md) for the workflow, and
[`capabilities.yaml`](skills/multi-harness-mgr/capabilities.yaml) for what each harness supports natively.

## Layout

```
skills/multi-harness-mgr/
  SKILL.md               workflow, confirmations, LLM responsibilities
  capabilities.yaml      per harness x kind: install/update/uninstall/list commands, verified flags
  schemas/               harness.yaml / harness.lock.yaml / history.jsonl
  scripts/               resolve · reconcile · plan · apply · validate · overlay
  tests/test_scenarios.py   14 lifecycle scenarios (local git fixtures, fake CLI runner)
```

## Status

- Commands marked `verified: false` in `capabilities.yaml` run only after a `--help` probe confirms them, or
  with `--trust-unverified`. Claude Code commands are checked against CLI 2.1.346.
- Manifest file patterns for agy / Kimi / Hermes plugins are placeholders. Adjust `manifestPatterns`.

## License

MIT
