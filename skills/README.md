# Skills

Skills are user-invocable workflows (typically via slash-command). Each
skill is a single `SKILL.md` file under `skills/<name>/`.

## Format

```markdown
---
name: <skill-name>
description: <one-line, used for skill discovery>
when_to_use: <triggers>
tools: <comma-separated, optional>
---

# <skill-name>

<Skill body — what to do, in what order. The runtime reads this and
follows it as instructions to the AI.>
```

## Included skills

| Slash | Purpose |
|---|---|
| `/wrap` | Commit + PR creation with security guard checks. |
| `/supervise` | Multi-wave plan dispatch with audit + risk-area abort. |
| `/verify-completion` | Independently re-verify a completion claim (mechanical evidence + refute-by-default judge) before "done" is accepted. |
| `/council-review` | Multi-vendor second-opinion code review. |
| `/review-md` | Create or refresh the repository-root REVIEW.md review rules and the generated review-history.md. |
| `/harness-help` | Router over the skills. |

Rarely used skills live in the optional `agent-harness-extras` plugin (`extras/skills/`):
`loop`, `harness-loop`, `harness-audit`, `manager-audit`, `persona-review`, `reorg-sync`,
`worker-setup`, `code-tour`, `brain-ingest`. Install with
`/plugin install agent-harness-extras@agent`; invoke as `/agent-harness-extras:<name>`.

## Adding a skill

1. Create `skills/<your-skill>/SKILL.md` with frontmatter + body.
2. Test in your AI runtime: ensure the slash-command resolves to it.
3. Document trigger keywords in your project's `CLAUDE.md` / `AGENTS.md` /
   `GEMINI.md`.

## Same-name resolution

When multiple sources define the same skill name (this framework + a
plug-in + a third-party skill bundle), the precedence is:

```
local in-place (skills/) > context-mode > superpowers > plug-in
```

Override per-project and document deviations in your adoption log (see
`rules/external-plugin-policy.md` "Record of adoptions").
