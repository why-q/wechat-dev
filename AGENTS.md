# AGENTS.md

## Agent Spec

- Document conclusions, trade-offs, and open questions that affect future work. Use summaries, not raw conversations. Do not record credentials or readers’ personal data.
- Speed up! Break work into small, independently reviewable changes. Use subagents for independent work that can run without conflicts. When a change is complete and its targeted checks pass, commit it immediately. Don’t wait for the rest of the task or bundle unrelated changes into the same commit.
- Always use worktree to enable parallel development.

## Project Documents

### BACKGROUND.md

Read [BACKGROUND.md](./BACKGROUND.md) when you need project context or past decisions. Record major changes and decisions there. Keep it brief, with only these two sections:

1. Background: Briefly describe the project's features and vision.
2. Records: Record key changes and decisions.

List entries in chronological order, one bullet per line, using `- YYYY-MM-DD: What changed.` Write in plain language and state what was done or decided. Keep the list free of tables, document links, and implementation details. In Chinese.

Example:

```
# BACKGROUND.md

## Background

本项目...（项目描述）

愿景如下：（列举宏观愿景）

- 愿景一
- 愿景二
- ...

## Records

- 2026-11-25: 增加 xxx 功能，修改 xxx 功能...
- 2026-11-26: 决策，由 xxx 变为 xxx...
- ...
```

### PROGRESS.jsonl

Use `.history/PROGRESS.jsonl` in the main worktree as the shared, append-only task log. From linked worktrees, find the main worktree with `git worktree list` and use that same file. Do not create per-worktree copies.

Only the main agent responsible for a task may append entries for it. Subagents report progress to that agent. After a handoff, the previous main agent stops writing entries for the task. Keep the log out of Git.

Fields:

- ts (YYYY-MM-DDTHH:mm:ssZ)
- task_id (Use a stable ASCII identifier, such as a UUID. Reuse it for all records for the same task.)
- status (in_progress, blocked, done, ...)
- summary (Summarize in one sentence.)
- next (Fill this in when the task is not yet complete, specifying the exact action or the condition for resuming.)
- ref (When there is evidence, fill it in with submit info or test command results, etc., to make it easy to review.)

Append when the status changes, a key verification result is achieved, or the next value changes. For the same task, the last record in the file prevails. If an error is found, append a correction and keep the history. Mark a task as `done` only when its acceptance criteria are met. If going live is part of the acceptance scope, wait until deployment verification is complete before recording its status as `done`.

For `summary`, `next` and `ref` fields, fill them in Chinese.

### Historical Documents

Store historical documents in `.history/` in the main worktree and consult them when you need details. Write them in Chinese. The project repository ignores `/.history/`.

- Discussion summaries: `.history/discussions`
- Plans: `.history/plans`
- Conversation summaries: `.history/conversations`
