# Benchmark history

Written by `repolace-eval history` from `BENCHMARK/data/`. Do not edit it by hand.

Every line is one run on its own. Do not add lines together, and do not read a difference between two rates as
a result: the intervals are wide and overlap. A paired comparison is in `BENCHMARK/REPORT.md` or
`BENCHMARK/site/data/report.json`. A pass is a task scored `passed`; every other planned row is a non-pass,
rows lost to the harness included. The interval is a 95% bootstrap over instances; its ends move by about two
points with the random seed, so another document can show a slightly different one for the same run.

## 18 instances (set `1082d99a`)

| Run | Enqueued | Commit | Model | Passed | Interval | Harness errors | Model spend | Median time |
|---|---|---|---|---|---|---|---|---|
| sweep-4 | 2026-10-23 | `f02ccb3` | vertex-gemini-3-1-pro-preview | 29/54 (53.7%) | 33% to 72% | 12 | $32.31 | 1,077 s |
| sweep-5 | 2026-10-24 | `f02ccb3` | vertex-gemini-3-8-flash | 8 so far | not a rate: 34 of 54 rows finished | 3 | $7.50 | 1,301 s |
| sweep-4b | 2026-10-24 | `f02ccb3` | vertex-gemini-3-1-pro-preview | 6 of 12 re-run rows | not a rate: chosen rows | 0 | $11.87 | 872 s |
| sweep-r1 | 2026-10-25 | `2a57210` | vertex-gemini-3-1-pro-preview, role split | 2 so far | not a rate: 10 of 54 rows finished | 3 | $7.57 | 1,016 s |
| sweep-e1 | 2026-10-28 | `6136644` | vertex-gemini-3-1-pro-preview, early-edit nudge | 31/54 (57.4%) | 35% to 78% | 0 | $40.30 | 1,167 s |
| sweep-r2 | 2026-10-28 | `90c0be7` | vertex-gemini-3-1-pro-preview, role split | 30/54 (55.6%) | 35% to 76% | 0 | $37.32 | 1,086 s |
| sweep-m1 | 2026-10-28 | `196bbfe` | vertex-gemini-3-8-flash, role split | 23/54 (42.6%) | 20% to 65% | 0 | $17.61 | 936 s |
| sweep-6 | 2026-11-14 | `54cf18c` | vertex-gemini-3-1-pro-preview | 28/54 (51.9%) | 31% to 72% | 3 | $48.79 | 1,025 s |
| sweep-6b | 2026-11-15 | `54cf18c` | vertex-gemini-3-1-pro-preview | 3 of 3 re-run rows | not a rate: chosen rows | 0 | $3.59 | 986 s |
