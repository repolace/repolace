# decisions.md

Choices made, and why. Newest entry last. One entry per decision: what was decided, the reason, who decided, and what would reopen it. The long-standing decisions in `CLAUDE.md` and `.claude/rules/` stay where they are; this file holds decisions taken from 2026-12-27 on, and links back to those where it changes one. Facts and run results go in `logs.md`, not here.

An option that was only proposed is not a decision. If the user has not chosen, write it under "Pending" at the bottom, not as an entry.

Entry format: `## YYYY-MM-DD - decision`, then **Decided by**, **Why**, **Reopen if**.

---

## 2026-12-27 - Keep a `logs.md` and a `decisions.md`

- **Decided by:** the user.
- **What:** two files at the repository root. `logs.md` records what happened (runs, findings, changes, mistakes). `decisions.md` records what was chosen and the reasoning. A session appends to them as it goes and reads them at the start, instead of reconstructing the state from `git`, stale docs and memory. The rule is in `.claude/rules/logs-and-decisions.md`.
- **Why:** on 2026-12-27 a status answer was wrong because the role-split sweeps were recorded in `BENCHMARK/data/` while `CLAUDE.md` and three other docs still said "partial runs". There was no single place that held the current state.
- **Reopen if:** the files drift from the code (check against `git log` and `BENCHMARK/data/` before trusting an old entry), or they grow past a size that is useful to read at session start; then split by year.

---

## 2026-12-27 - Close Phase 2; the role split stays unmerged

- **Decided by:** the user ("close Phase 2 and commit").
- **What:** Phase 2 is closed. The worker pool, conflict resolver and UI are on `main`. The role split stays on `origin/phase-2/agents` (`90c0be7`), off by default, not merged, and no new split-against-single sweep is run.
- **Why:** it was measured on two complete 54-row grids, `sweep-r2` 30/54 and the mixed-model `sweep-m1` 23/54, against the single agent's 29/54 official and 35/54 substituted. Exact McNemar on run index 0 is 3 to 0 and 4 to 0 for the baseline (p = 0.25 and 0.125). That is no detectable difference, with the direction favouring the single agent. The merge rule (beat, or at least not regress, the single agent on the same instances) is not met. See `logs.md`, 2026-12-27.
- **Docs updated:** `CLAUDE.md` (Phase 1 status, Phase 2 heading), `README.md`, `docs/benchmark.md`, `docs/INTERVIEW_GUIDE.md`, `BENCHMARK/REPORT.md`, `BENCHMARK/blog-facts.md`.
- **Reopen if:** a change to the split (new prompts, tools or models) is made and a pre-registered comparison on at least the same instances is run, with the user's go-ahead and a cost cap per `.claude/rules/benchmark.md`.

---

## 2026-12-27 - Phase 3 scope, hosting and spend

- **Decided by:** the user, by approving the Phase 3 plan.
- **What:** all of Phase 3 (tracing, metrics, logs, Grafana, the task page on real spans, the full test suite, benchmark growth). The Grafana stack runs on an AWS VM of its own. **No paid model runs**, so the grown benchmark set gets no pass rate yet (this replaces an earlier answer of up to $75). The AWS account is verified first, through the CLI profile `repolace`, and must be the app host's account.
- **Settled defaults in that plan:** trace context is stored on the task row (`tasks.traceparent`), not in the Celery message, so it survives a republish by the sweeper. The live five-step view stays on `task_stages`, because a span is exported only when it ends. Grafana gets no public hostname. Benchmark tasks show no timeline.
- **Why a separate VM:** the app host has 8 GiB and already runs the stores, torch and the sandboxes.
- **Reopen if:** the VM's monthly price, looked up before the deploy, is not acceptable; or the user approves a sweep on the new instance set.

---

## 2026-12-27 - The observability host's size and cost

- **Decided by:** the user, asked about "about $32 a month for a `t4g.medium` observability server in the `repolace` account".
- **What:** one `t4g.medium` with 50 GiB of encrypted disk. The deploy itself still needs its own approval.
- **Why not `t4g.small`:** its 2 GiB is less than the 2.8 GiB the five services may use.
- **Reopen if:** measured memory use on the host is far below the limits, or telemetry outgrows the disk.

---

## Pending (proposed, not decided)

- A monthly AWS budget with an email alert. The account has none; it needs an amount and an address from the user.
- Private bench repositories for the 18 new instances of benchmark set v2, which its gold validation needs.
