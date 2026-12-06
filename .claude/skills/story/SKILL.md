---
name: story
description: Start work on a Jira story of project "DRN" (key KAN) (e.g. /story KAN-12) - reads the story, plans, and follows the team workflow.
---
Work on Jira story $ARGUMENTS following docs/projektmanagement.md section 6:

1. Read the story via the Atlassian MCP server (summary, description, acceptance criteria, links/blockers). If blockers are open, stop and report.
2. Read the relevant sections of docs/architektur.md and related ADRs.
3. Enter plan mode: list files to touch, tests per acceptance criterion, VRAM/license impact, risks.
4. Move the story to "In Progress" (Jira status "In Arbeit"; pick the transition by its target status), post the plan as a comment on the Jira story and wait for approval by the PO or the PM session (a `[PM]` comment or message). Do not start implementing before that.
5. After approval: create branch feat/<KEY>-<slug>, write tests first, implement, run `make check` (and `make test-gpu` for GPU code).
6. Run subagent `reviewer` (plus `license-auditor`, `vram-guard`, `flight-safety` where relevant) and fix BLOCKERs.
7. Open the PR titled "<KEY>: <summary>", move the story to "In Review" (Jira status "Wird überprüft"; pick the transition by its target status), comment with PR link and measured values (runtime, peak VRAM).
8. Self-merge (docs/projektmanagement.md section 6): merge the PR yourself (merge commit) only if ALL hold: `make check` green (and CI once it exists), `reviewer` has no BLOCKERs, PR is conflict-free, and it touches nothing under `flight/`, `CLAUDE.md`, `.claude/hooks/`, `.claude/settings.json`, `.claude/agents/`, `.claude/skills/` or `licenses/`. Otherwise leave the merge to the PM session. After merging, comment the merge commit on the story.
9. Keep Jira current: whenever the work changes state (blocked, waiting for a decision, PR reopened), say so in a story comment, so the board always shows what is happening.
Never set the story to Done yourself.
