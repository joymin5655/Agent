# 리뷰 규칙

이 저장소의 변경을 볼 때 쓰는 규칙입니다. 기준 브랜치에서 읽으므로 PR이 자기 규칙을 바꿀 수 없습니다.
규칙마다 git 이력 근거가 있고, 자동 검사가 이미 잡는 것은 넣지 않았습니다.

## 규칙

- **R-01** · core/hooks/*.sh · 훅이 입력을 풀지 못하거나 거부 메시지를 만들지 못해도 거부·확인 결정이 사라져 허용으로 빠지지 않는다 · 확인 방법: diff에서 디코드·렌더 경로에 새로 붙은 `|| true`·빈 출력 분기를 찾고 `bash core/tests/hook-input-decode-test.sh` 와 `bash core/tests/context-mode-guard-test.sh` 실행 · 근거: 2442f2f (pre-tool-guard.sh·context-mode-guard.sh에 디코드 실패 처리 추가), 463d651 (context-mode-guard.sh 렌더 실패 대비)
- **R-02** · core/hooks/hook_config.py, core/hooks/pre-tool-guard.sh · risk_areas를 선언했는데 설정을 읽지 못하면 선언 경로를 빈 목록으로 보지 않고 닫힌 쪽(거부)으로 판정한다 · 확인 방법: `bash core/tests/risk-area-wiring-test.sh` · 근거: 7110ca9 (두 파일에 PyYAML 불가 시 거부 분기 추가)
- **R-03** · core/git-hooks/pre-push, core/hooks/hook_config.py · 변경 파일 목록을 위험 경로 검사에 넘길 때 비ASCII 경로가 따옴표·이스케이프로 바뀌거나 디코드 예외로 선언 영역 전체가 빠지지 않는다 · 확인 방법: `bash core/tests/risk-area-config-test.sh` · 근거: 94c8116 (pre-push에 core.quotepath=off, hook_config.py 입력을 바이트로 읽음)
- **R-04** · core/infra/*.sh · 검증기·레지스트리 같은 하네스 파일은 작업 중인 프로젝트 루트가 아니라 스크립트 위치 기준 경로로 찾는다 · 확인 방법: `git diff origin/main -- core/infra | grep -E '^\+.*REPO_ROOT/(core|agents)/'` 에 새 줄이 없어야 함 · 근거: a8d02c5 (completion-gate.sh·manager-audit.sh에 HARNESS_ROOT 도입)
- **R-05** · core/hooks/circuit-breaker.py · 종료 코드는 값이 아니라 있는지로 판정하고(0을 거짓으로 취급 금지), 출력 글자 판독은 Codex 전용 허용 목록 밖으로 넓히지 않는다 · 확인 방법: `bash core/tests/circuit-breaker-test.sh` · 근거: e2ed57a (실패 신호 3단계로 재정리), ef78310 (exit_code 0 버림 수정)
- **R-06** · core/hooks/plan-gate.py · 승인·보류 표시 파일은 일반 파일만 열고, 쓰기 실패나 일부만 써진 상태가 게이트를 여는 쪽으로 바뀌지 않는다 · 확인 방법: `bash core/tests/plan-gate-test.sh` · 근거: e3aa23d (읽기 검증, 짧은 쓰기 반복, 정리 경합 처리)
- **R-07** · core/infra/supervisor-goal.sh, core/infra/completion-gate.sh, core/infra/supervisor-goal-audit.sh · 확인한 검사가 0개이면 통과가 아니라 미검증으로 처리하고, 진행 중이 아닌 목표나 감사 실패 상태에서는 다음 단계로 넘어가지 않는다 · 확인 방법: `bash core/tests/supervisor-goal-addwave-test.sh` 와 `bash core/tests/completion-gate-test.sh` 와 `bash core/tests/supervisor-goal-audit-test.sh` · 근거: 54eb6d5 (세 파일에 미검증 종료 코드 4와 진행 거부 추가)
- **R-08** · setup.sh · `--dry-run`을 처리하지 않는 모드가 시험 실행 요청을 무시한 채 실제 설치를 하지 않는다 · 확인 방법: `bash setup.sh --claude --dry-run` 이 종료 코드 2로 끝나는지 확인하고 `bash core/tests/instruction-setup-test.sh` 실행 · 근거: 6b1df61 (setup.sh에 모드 조합 거부 추가)
- **R-09** · core/hooks/pre-tool-guard.sh · `rm -rf` 넓은 삭제 차단의 예외는 임시 폴더(/tmp, /var/folders) 아래 글자 그대로의 경로 하나와 한 줄짜리 명령으로만 두고, 글롭·`..`·바로가기(링크)·다른 명령이 섞인 줄은 막는 쪽을 유지한다 · 확인 방법: `bash core/tests/pre-tool-guard-test.sh` · 근거: 76c1381 (#264, 임시 경로 예외를 문자 그대로·부모 폴더 실재로 좁힘)

## 검사

- `bash core/tests/registry-drift.sh` (CI validate-plugin)
- `bash core/tests/sanitize-audit.sh` (CI sanitize, 공개 저장소라 비공개 프로젝트 흔적 금지)
- `bash core/tests/doc-reality.sh` (CI doc-reality)
- `bash core/tests/supply-chain-scan.sh` (CI supply-chain-scan)
- `python3 evals/run-evals.py` (CI evals)
- `bash core/tests/verify-all.sh --shard 1/4` 부터 4/4 (CI verify-all, 모든 core/tests 검사)
- `python3 -m ruff check core/` (AGENTS.md 빠른 명령)

## 보고하지 않음

- 인라인 `python3 -c`·`python3 -` 에 `-I` 가 빠진 곳: `core/tests/inline-python-safepath-test.sh` 가 verify-all 안에서 이미 잡는다.
- 플러그인 판 번호 올림과 CHANGELOG 갱신 줄: 2줄 이하 변경이며 매 수정 커밋에 따라온다 (8a8f3ae, e2ed57a).
- `legacy/` 아래 파일: 보관용이며 sanitize 검사에서도 제외된다 (CI sanitize 단계).
- 셸 스타일·ruff·shellcheck 경고: CI verify-all 이 고정 판 도구로 이미 검사한다.

@review-history.md
