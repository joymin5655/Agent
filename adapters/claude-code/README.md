# Claude Code Adapter

Thin pass-through adapter for [Claude Code](https://claude.com/claude-code).

## Why so thin?

Claude Code's native hook protocol (stdin event JSON + stdout decision JSON)
**is** the canonical protocol that this framework was designed around. The
adapter exists only to:

1. Resolve `<hook-name>` → `core/hooks/<hook-name>` absolute path.
2. Run the hook with stdin/stdout/stderr/exit-code untouched. Three Python hooks that nearly
   always have nothing to do on a Bash call are skipped when the event shows that
   (`nothing_to_do` in `adapter.sh`).
3. Silently no-op if the hook file is missing (never block Claude Code on
   infra glitches — only block on actual policy violations).

## Install

```bash
# 1. Clone framework somewhere stable, e.g.
git clone https://github.com/joymin5655/Agent.git ~/Agent

# 2. Copy the template + replace placeholder
cp ~/Agent/adapters/claude-code/settings.json.template /tmp/claude-settings.json
sed -i.bak "s|{{FRAMEWORK_ROOT}}|$HOME/Agent|g" /tmp/claude-settings.json
rm /tmp/claude-settings.json.bak

# 3. Merge into ~/.claude/settings.json
#    (or copy directly if you have no existing config)
```

Or run `setup.sh --claude` from the repo root, which automates the above.

## Test

```bash
# Synthetic deny event — secrets/ Bash access
echo '{"event":"PreToolUse","tool_name":"Bash","tool_input":{"command":"cat secrets/foo.env"}}' \
  | ./adapter.sh pre-tool-guard.sh

# Expected stdout JSON: permissionDecision="deny"
```

See `tests/` for the full smoke-test suite.

## Hook coverage

The `settings.json.template` wires up:

| Event | Matcher | Hook |
|---|---|---|
| SessionStart | `*` | `agent-session-start.sh`, `session-init.py` |
| Stop | `*` | `session-quality-gate.py`, `brain-capture.py`, `session-close.sh` |
| UserPromptSubmit | `*` | `agent-session-heartbeat.sh`, `supervisor.py` |
| PreToolUse | `Bash` | `pre-tool-guard.sh`, `floor-guard.py` |
| PreToolUse | `Bash\|mcp__.*` | `r4-mutex-check.sh` |
| PreToolUse | `mcp__.*context[-_]mode__ctx_(batch_)?execute(_file)?` | `context-mode-guard.sh` |
| PreToolUse | `Write\|Edit\|MultiEdit` | hardcoding, secret, mutex, TDD, spec, supervisor, plan-scope hooks |
| PreToolUse | `Write\|Edit\|MultiEdit` | `floor-guard.py` (warn-only) |
| PreToolUse | selected WebFetch and MCP tools | `secret-content-scan.py` |
| PostToolUse | `ExitPlanMode\|Task\|Agent` | plan gate, supervisor, model-routing observer |
| PostToolUse | `Bash` | circuit breaker, rubric commit observer |
| PostToolUse | `Write\|Edit\|MultiEdit` | `r4-file-mutex-register.sh` |

Claude runs all matching handlers in parallel. Registration order is not
execution order; decision precedence supplies the safety ordering.

Adapt per-project by editing `hook-config.yml` (paths, risk areas, exempt
globs) — the core hooks read it.
