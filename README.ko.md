<h1 align="center">multi-harness-mgr</h1>

<p align="center">
  의도 파일 하나로 여러 코딩 에이전트 하네스에 플러그인·스킬·MCP·LSP를 설치, 업데이트, 삭제합니다.
</p>

<p align="center">
  <a href="README.md">English</a> | <b>한국어</b>
</p>

---

## 개요

Claude Code 플러그인(스킬 1개 + 스크립트)입니다. 대상 하네스는 Claude Code, Codex, Copilot CLI,
Antigravity(`agy`), OpenCode, Kimi Code, Hermes, Orca Bot입니다. 하네스 자체가 아니라 **하네스에 붙는 확장**을 관리합니다.

- **네이티브 우선**: 각 도구의 CLI나 문서화된 설정 파일로 설치합니다.
- **APM은 타깃별 fallback**: 네이티브 지원이 없는 타깃만 APM으로 설치합니다. `apm.yml`의 의존성 항목마다 `targets:`를 지정하기 때문에, 네이티브로 설치된 하네스는 건드리지 않습니다.
- **선언형**: `harness.yaml`(원하는 상태)을 lock 파일, 그리고 실제 설치 상태와 비교합니다. 그 결과로 타깃별 설치·업데이트·재설치·삭제·복구 계획을 만듭니다.
- **반복 실행 비용이 낮음**:
  - 변경 여부는 `git ls-remote`와 하위 디렉터리 tree SHA로 판정합니다.
  - `--help` 확인 결과는 CLI 버전별로 캐시합니다.
  - LLM은 변경 한 줄짜리 계획표만 읽습니다.

## 설치

```bash
claude plugin marketplace add posimind/multi-harness-mgr
claude plugin install multi-harness-mgr@posimind-tools
pip install pyyaml jsonschema
```

## 사용

평소 말로 요청하면 됩니다. 예: "team-tools의 code-review를 claude, codex, agy에 설치해줘", "pdf-helper는 codex에서만 빼줘",
"전부 업데이트해줘". 그러면 스킬이 `~/.multi-harness-mgr/harness.yaml`을 고치고, 계획을 보여 주고, 확인을 받은 뒤 적용합니다.

절차는 [`SKILL.md`](skills/multi-harness-mgr/SKILL.md)에 있습니다. 하네스별 지원 범위는 [`capabilities.yaml`](skills/multi-harness-mgr/capabilities.yaml)을 참고하세요.

## 현황

- `verified: false`로 표시된 명령은 `--help` 확인을 통과했거나 `--trust-unverified`를 준 경우에만 실행합니다. Claude Code 명령은 CLI 2.1.346에서 확인했습니다.
- agy, Kimi, Hermes 플러그인의 매니페스트 파일 이름은 임시로 정한 값입니다. `manifestPatterns`를 사내 환경에 맞게 수정하세요.

## 라이선스

MIT
