# Evals

How well does the design agent turn a project description into a verified parts list?
This folder holds the test projects; the runner lives in `backend/evals/`.

## Cases

`cases.json` has 15 projects: 13 that the catalog can satisfy (`expect: "design"`)
and 2 that it can't, because the request is far over budget (`expect: "no_design"`).
Each solvable case has a hand-built design in `references/` that passes the verifier,
which proves the case is solvable with today's catalog. The test suite re-checks this,
so a catalog change that breaks a case fails CI.

They cover mobile robots (DC motors, batteries), servo builds that need split power
rails (quadruped, robot arm), steppers, wall-powered sensor projects, a 3.3V/5V
level-shifting trap, a tight budget, and a sensor whose 5.0V limit rules out the
5.25V USB rail.

## Grading

All checks are deterministic: no model judges another. A case passes when every
check that applies passes:

| check | meaning |
|---|---|
| `outcome` | a design came back iff the case expects one; for `no_design`, only a real give-up (repeated rejections, iteration cap) counts, not a refusal or truncation |
| `parts_exist` | every BOM part id is in the catalog |
| `verified` | the verifier, re-run independently on the returned design, finds no errors |
| `budget` | the BOM total, recomputed from catalog prices, is within budget |
| `requirements` | the BOM has what the prompt asked for (e.g. 12 servos, a USB supply) |

Each row also records calls, tool calls, rejected submissions, tokens, cost, latency,
and verifier warnings.

## Running

From `backend/`:

```sh
uv run python -m evals.run                 # oracle: replays references, should be 15/15
uv run python -m evals.run --mode null     # null: never designs, should pass only the 2 no_design cases
uv run python -m evals.run --mode live --max-cost 0.25   # real model calls, costs money
```

`--case <id>` and `--tag <tag>` narrow the set. Oracle and null are free and check the
harness itself: if oracle drops below 100% or null rises above the no_design count,
the grader or a reference is broken.

Live mode only runs models with a price in `PRICES` (`backend/evals/run.py`). It
applies an estimated spend guard: before every model call it reserves a pessimistic
estimate of that call (full `max_tokens` output, plus input at 3 characters per token
billed at the cache-write rate) and stops the run if that would cross `--max-cost`.
The SDK doesn't retry, so no call slips past the guard, and any API error stops the
run, since that call's cost is unknown.

## Output

Each run writes `results/<run id>/` (gitignored):

- `results.jsonl`: one graded row per case
- `traces/<case>_rep0.json`: the full conversation, tool calls included
- `errors.jsonl`: attempts that couldn't be graded (API error, spend guard)
- `summary.json`: pass rate with a 95% Wilson interval, split by expected outcome and tag, plus cost and tokens

Live runs also append their summary to `history.jsonl`, which is committed, to
track scores and spending over time.
