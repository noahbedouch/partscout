# Evals

How well does the design agent turn a project description into a verified parts list?
This folder holds the test projects; the runner lives in `backend/evals/`.

## Cases

`cases.json` has 23 projects: 18 that the catalog can satisfy (`expect: "design"`)
and 5 that it can't (`expect: "no_design"`): three far over budget, and two that need
a part the catalog doesn't carry (a buzzer, a display). A PIR motion project is on each side: a people counter
that needs no output device, and an alarm that names a buzzer. (One earlier case asked
for an "alarm" without naming a sounder, so a design and a not-in-catalog report were
both defensible; live runs flipped between them.)
Every case has the correct answer in `references/`: a hand-built design that passes
the verifier (`<id>.json`), or an infeasibility report whose evidence holds
(`<id>.infeasible.json`). The test suite re-checks these, so a catalog change that
breaks a case fails CI.

They cover mobile robots (DC motors, batteries), servo builds that need split power
rails (quadruped, robot arm), steppers, wall-powered sensor projects, a 3.3V/5V
level-shifting trap, a tight budget, and a sensor whose 5.0V limit rules out the
5.25V USB rail.

Seven harder cases were added once every live run scored 16/16, each aimed at a
mistake seen in traces or a check the old cases never reached. Each one's obvious
wrong answer fails verification:

| case | trap |
|---|---|
| `esp32-ultrasonic-array` | 8 signal lines need two 4-channel level shifters, and the ESP32 has no 3.3V pin for their low side, so it needs a regulator |
| `camera-slider` | one 12V adapter can't carry the stepper plus a buck for the servo and Uno (2.22A against 2A), so it takes two supplies |
| `robot-arm-6dof` | six MG996Rs stall at 15A: three 5.5A regulators at two servos each, assigned with `source_unit` |
| `wifi-logger-under-32` | the ESP32 puts it $1.95 over budget (and its 5V rail is too high for the BME280); the Pico W fits |
| `metal-gearmotor-rover` | four motors need two dual drivers, and the Pico needs a buck from the 2S pack |
| `oled-desk-clock` | not in catalog: there's no display |
| `robot-arm-6dof-under-70` | over budget: six MG996Rs and a LiPo alone cost $80 |

## Grading

All checks are deterministic: no model judges another. A case passes when every
check that applies passes:

| check | meaning |
|---|---|
| `outcome` | solvable cases return a design; `no_design` cases return an accepted `report_infeasible`. Giving up any other way (repeated rejections, iteration cap, refusal) fails, since the user gets no explanation |
| `reason` | `no_design`: the report gives the case's reason (`over_budget` or `not_in_catalog`) |
| `evidence` | `no_design`, over budget: the requested parts in the report, counted only up to the requested quantities, cost more than the budget. Any such subset proves the request impossible, so the report needn't list every requirement, and padding the list with other parts or inflated counts adds nothing. Not in catalog: the report's `missing` list names one of the case's `missing_any` words, so it reports the right absence |
| `parts_exist` | every BOM part id is in the catalog |
| `verified` | the verifier, re-run independently on the returned design, finds no errors |
| `budget` | the BOM total, recomputed from catalog prices, is within budget. Catalog parts only: items the notes say to buy elsewhere (wire, chassis, chargers) aren't priced, so a real build costs more |
| `requirements` | the BOM has what the prompt asked for (e.g. 12 servos, a USB supply) |

Each row also records calls, tool calls, tokens, cost, latency, verifier warnings,
and every final answer the verifier sent back (`rejections`: the checks it failed and
the message the agent saw). `first_try` is true when the case passed with no rejection
to recover from. Once every case passes, the first-try rate is the number that still
moves, so the summary reports it alongside the pass rate, with rejections counted per
check.

## Running

From `backend/`:

```sh
uv run python -m evals.run                 # oracle: replays references, should be 23/23
uv run python -m evals.run --mode null     # null: never answers, should be 0/23
uv run python -m evals.run --mode live --max-cost 0.25   # real model calls, costs money
```

`--case <id>` and `--tag <tag>` narrow the set. Oracle and null are free and check the
harness itself: if oracle drops below 100% or null rises above 0%, the grader or a
reference is broken.

Live mode only runs models with a price in `PRICES` (`backend/app/pricing.py`). It
applies an estimated spend guard: before every model call it reserves a pessimistic
estimate of that call (full `max_tokens` output, plus input at 3 characters per token
billed at the cache-write rate) and stops the run if that would cross `--max-cost`.
The SDK doesn't retry, so no call slips past the guard, and any API error stops the
run, since that call's cost is unknown.

## Replaying past runs

```sh
uv run python -m evals.replay              # every saved live run in results/
uv run python -m evals.replay <run dir>    # one run
```

Free and offline: for each saved live run it prints the score recorded at the time
next to the score the current code gives the same final answers, and re-checks every
rejected answer against the current verifier, marking the ones it would now accept.
That shows whether a verifier change fixes a false positive without paying for a live
run. (A rejection that's now accepted could also be a check that got weaker; the line
says what it was rejected for.) Saved traces don't include the results of a run's
last turn, so replay misses a rejected answer sent alongside the accepted one; live
runs record rejections as the agent makes them, so their own counts are complete.

`regressions/` keeps those rejected answers verbatim, so they survive after the
gitignored results are deleted. `tests/test_regressions.py` replays each one: the
`accept` files were false positives that must stay accepted, and the `reject` files
were real mistakes that must still fail with the same checks.

## Output

Each run writes `results/<run id>/` (gitignored):

- `results.jsonl`: one graded row per case
- `traces/<case>_rep0.json`: the full conversation, tool calls included
- `errors.jsonl`: attempts that couldn't be graded (API error, spend guard)
- `summary.json`: pass rate with a 95% Wilson interval, split by expected outcome and tag; first-try passes and rejections per check; cost and tokens

Live runs also append their summary to `history.jsonl`, which is committed, to
track scores and spending over time.
