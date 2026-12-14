<!-- review-md:v1 head=6d29aed8120f fixes=57 reverts=0 records=0 blocks=0 public -->
# 리뷰 이력 (자동 생성 — 손으로 고치지 않음)

`review-md.py build`가 git 이력(과 비공개 모드의 검토 기록)에서 다시 만든 파일입니다. REVIEW.md 규칙을 쓰기 위한 근거이며 합치기·위험 판단의 입력이 아닙니다 (위험 경로 목록은 따로 만들거나 손으로 관리하지 않습니다).

## 자주 고친 곳

점수 = 되돌림 3 + 긴급 수정 2 + 수정 1 + 회귀 1(수정 직전 10개 변경 안에 같은 파일을 바꾼 일반 변경이 있음) + 검토 차단 1(최대 3), 최근 절반은 2배. 점수 3 이상이고 사건 2건 이상만 적습니다. 한 커밋에서 2줄 이하만 바뀐 파일(판 번호 올림 등)은 사건으로 세지 않고, 같은 사건에서 나온 파일은 한 행으로 묶습니다. 분류는 정적 위험 경로 규칙과 겹치는지만 표시합니다.

| 파일 | 점수 | 사건 | 함께 고친 시험 | 분류 |
|---|---|---|---|---|
| `core/hooks/pre-tool-guard.sh` | 36 | 수정 12 · 회귀 6 | `core/tests/pre-tool-guard-test.sh`, `core/tests/risk-area-wiring-test.sh` | 이력만 |
| `setup.sh` | 20 | 수정 7 · 회귀 5 | `core/tests/bootstrap-test.sh`, `core/tests/setup-doctor-test.sh` | 이력만 |
| `core/hooks/context-mode-guard.sh` | 16 | 수정 6 · 회귀 2 | `core/tests/context-mode-guard-test.sh`, `core/tests/inline-python-safepath-test.sh` | 이력만 |
| `core/hooks/r4-mutex-check.sh` | 10 | 수정 4 · 회귀 2 | `core/tests/agent-proxy-test.sh`, `core/tests/claude-extended-events-test.sh` | 이력만 |
| `core/infra/manager-audit.sh` | 10 | 수정 3 · 회귀 3 | `core/tests/manager-audit-test.sh`, `core/tests/supervisor-goal-audit-test.sh` | 이력만 |
| `core/infra/supervisor-goal.sh` | 10 | 수정 4 · 회귀 1 | `core/tests/completion-gate-test.sh`, `core/tests/supervisor-goal-audit-test.sh` | 이력만 |
| `core/hooks/circuit-breaker.py` | 9 | 수정 4 · 회귀 2 | `core/tests/circuit-breaker-test.sh`, `core/tests/bootstrap-test.sh` | 이력만 |
| `adapters/antigravity/antigravity-worker.sh` | 8 | 수정 4 | `core/tests/antigravity-worker-test.sh`, `core/tests/manager-audit-test.sh` | 이력만 |
| `core/hooks/plan-gate.py` | 8 | 수정 3 · 회귀 1 | `core/tests/plan-gate-test.sh`, `core/tests/codex-models-test.sh` | 이력만 |
| `core/infra/supervisor-goal-audit.sh` | 8 | 수정 3 · 회귀 1 | `core/tests/supervisor-goal-audit-test.sh`, `core/tests/completion-gate-test.sh` | 이력만 |
| `core/git-hooks/pre-push` | 6 | 수정 2 · 회귀 1 | `core/tests/risk-area-config-test.sh` | 이력만 |
| `core/hooks/brain-capture.py` | 6 | 수정 2 · 회귀 1 | `core/tests/brain-capture-test.sh`, `core/tests/context-mode-guard-test.sh` | 이력만 |
| `core/hooks/hook_config.py` | 6 | 수정 2 · 회귀 1 | `core/tests/risk-area-config-test.sh`, `core/tests/risk-area-wiring-test.sh` | 이력만 |
| `core/infra/completion-gate.sh` | 6 | 수정 3 | `core/tests/completion-gate-test.sh`, `core/tests/supervisor-goal-audit-test.sh` | 이력만 |
| `adapters/claude-code/settings.json.template` | 5 | 수정 3 · 회귀 1 | `core/tests/brain-capture-test.sh`, `core/tests/claude-extended-events-test.sh` | 이력만 |

## 있었던 일

되돌림·긴급 수정 기록이 없습니다.

## 근거

- 기간: 2026-04-30 ~ 2026-12-14 (첫 부모 이력 273개, 봇 제외)
- 사건: 수정 57 (긴급 포함) · 되돌림 0 · 검토 기록 0
- 출처: git 첫 부모 이력
- 생성기: review-md.py v1
