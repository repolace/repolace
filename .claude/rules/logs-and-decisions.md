---
description: "Keep logs.md (what happened) and decisions.md (what was chosen and why) current"
---

# logs.md and decisions.md

Two files at the repository root are the working record of the project. Read both at the start of a session, before answering "where did we leave off" or "what phase are we at". Do not answer from `CLAUDE.md` or memory alone; they go stale (on 2026-12-27 `CLAUDE.md` still said the role split had only partial runs after two full sweeps had been recorded).

- **`logs.md`**: what happened. Dated entries, newest last, never rewritten. A run, a finding, a merge, a failed attempt, a mistake. Each entry names the file, run id, commit or command that proves it, and marks anything not checked this session as `unverified`.
- **`decisions.md`**: what was chosen and why. One entry per decision, with who decided, the reason, and what would reopen it. Only things the user chose, or a settled default the user was told about. A proposal the user has not answered goes under "Pending", not as a decision.

## When to write

- Append to `logs.md` after any benchmark or sweep run, merge, deploy step, or finding that changes what is true of the project, and after a mistake you corrected.
- Append to `decisions.md` as soon as the user decides something, in the same turn.
- A correction of an earlier entry is a new entry that links the old one.

## Rules

- Before using a figure from either file, check it against its source (`BENCHMARK/data/`, `git log`, the run directory). The files are a record, not an oracle.
- Do not put secrets, keys or the user's personal details in either file.
- Do not duplicate `CLAUDE.md` or the area rules. When a decision changes one of them, record the decision and link the file, and say whether the file was updated.
- These files are not a substitute for the benchmark's own records in `BENCHMARK/` and `eval/runs/`.
