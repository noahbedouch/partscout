<img src="assets/icon.svg" width="64" height="64" alt="">

# PartScout

[![CI](https://github.com/noahbedouch/partscout/actions/workflows/ci.yml/badge.svg)](https://github.com/noahbedouch/partscout/actions/workflows/ci.yml)

**[Try it live →](https://partscoutdemo.netlify.app/)** Saved examples open instantly. A new
design runs a real agent call on a small daily budget, and the free API server can take
about a minute to wake up the first time.

Describe a hardware project in plain English ("a quadruped robot with 12 servos and a
distance sensor, battery powered, under $250") and get back a parts list that has been
checked to actually work together: real catalog parts, quantities, prices, how each
part gets power and signals, and step-by-step power wiring.

**The AI proposes, deterministic code verifies.** A Claude agent reads the project and
picks parts from a structured catalog. Plain Python then checks the design the way an
engineer would: does every input get a voltage it can take, can each supply carry the
peak current of everything on it, does every part get the signals it needs from a
part that has them to give, are there enough level-shifter channels for the links
between 3.3V and 5V logic, and is it within budget. Any failure goes back to the agent as a specific error, and
it revises until the design passes or it reports that the catalog can't do it.

![PartScout designing a 4-servo robot arm: the parts list, the verification result, and the generated power wiring](assets/demo.gif)

*A 4-axis robot arm request on Claude Haiku. The agent splits the four MG996R servos
across two 5.5A regulators (5A peak stall each) and powers the Uno from a separate
UBEC; the power wiring at the bottom is generated from the checked design. The wait
for the agent is sped up 8x.*

## How it works

```mermaid
flowchart LR
    UI[React UI] -->|POST /designs| API[FastAPI]
    API --> Agent[Agent loop]
    Agent <-->|tool use| Claude[Claude]
    Agent -->|search_parts / get_part| Catalog[(Catalog)]
    Agent -->|check_power: dry run| Verifier{Verifier}
    Agent -->|submit_design| Verifier
    Verifier -->|errors| Agent
    Verifier -->|passes| Result[Verified design + generated power wiring]
    Agent -->|report_infeasible| Report[Why it can't be built]
```

- **Agent** (`backend/app/agent.py`, `tools.py`): a tool-use loop. The model searches
  the catalog, then submits a design: BOM lines, power connections (which output feeds
  which input, and which unit of a supply when there are several), signal
  connections, and settings for adjustable regulators. Before submitting it can call
  `check_power`, a dry run of the verifier's power checks on a draft that also shows
  each supply's peak load against its limit, so it can size supplies before a rejection
  instead of after one. If the request can't be met
  (over budget, a part the catalog doesn't carry), it calls `report_infeasible`, which
  is also checked: a budget claim must list parts whose catalog prices exceed the
  budget, and a missing-part claim is rejected if a catalog search finds the part.
- **Verifier** (`backend/app/verify/`): no model calls. It walks the power tree from
  the loads up, so a regulator is charged for its loads' peak current scaled by voltage
  and efficiency, and each unit of a multi-unit supply is checked on its own. It checks
  voltage ranges, current limits (warning near limits that are estimates rather than
  ratings), battery runtime, motor driver voltage and current, signal coverage and pin
  capacity, logic levels (direct 3.3V/5V links are errors, and level-shifter channels are
  counted; which signal goes through which channel isn't modeled, so it's a warning),
  I2C address clashes, and budget.
- **Generated wiring**: the power wiring the builder follows is produced from the
  verified connections, not written by the model, so it can't disagree with what was
  checked. Model-written notes are shown separately and labelled as unchecked.

## Evals

`evals/` scores the agent on 23 projects with deterministic grading: no model judges
another. 18 should produce a design (robot cars, a quadruped, robot arms, a camera
slider, sensor projects, a level-shifting trap, tight budgets) and 5 should not (far
over budget, or needing a part the catalog lacks). A design passes if the verifier,
re-run independently, finds no errors and it has what the prompt asked for; a refusal
passes only with the right reason and evidence. Every case has a hand-built reference
answer, and the oracle and null runs (all references, no answers) check the grader
itself in CI.

Latest live run on Claude Haiku 5.5 (from [`evals/history.jsonl`](evals/history.jsonl)):

| | |
|---|---|
| Passed | 23/23 |
| Passed on the first answer | 21/23. Both retries were notes that told the builder to dial in a regulator voltage, which belongs in `output_settings`; none were power errors |
| API cost for the whole suite | $0.084 |
| Mean model calls per case | 3.9 |

Before the agent had `check_power`, the previous run passed 22/23 (23/23 once a grading
rule that was too strict was fixed) with 18/23 on the first answer; three of its four
retries were power errors. One run each, so treat the change as a strong signal rather
than a measured rate. The dry runs cost about 0.8 extra model calls per case.

The first-try rate is the number to watch: once the pass rate reached 100%, it was the
only one that still moved. Each run records every rejection with the checks it failed,
and `python -m evals.replay` re-scores saved runs against the current code for free,
so verifier changes are checked against past model answers without new API calls.
`evals/regressions/` keeps 25 of those past rejections verbatim as tests: false
positives that must stay accepted, and real mistakes that must stay rejected.

Details: [`evals/README.md`](evals/README.md).

## What I learned

- **Text heuristics on model output were the biggest source of wasted work.** The
  verifier once read the model's free-text notes for power-routing instructions. Each
  new wording ("left unused because", "not the V+ terminal", "not driven from") got a
  correct design rejected, and each fix only covered the wording that broke. The
  durable fix was structural: generate the wiring instructions from the verified
  connections and stop trusting notes for anything that matters.
- **Giving the model the checker beat giving it more rules.** Power mistakes kept
  getting through even as the prompt spelled out how to add up stall currents. Exposing
  the verifier's own power checks as a dry-run tool, with each supply's load against its
  limit, took power rejections from three in a run to none.
- **A saturated metric hides progress.** Ten live runs in a row scored 100%, so they
  said nothing about whether changes helped. Recording first-try passes, and adding
  cases aimed at the mistakes seen in traces, made the evals informative again.
- **Check the grader as hard as the model.** Grading rules that asked for more than
  the prompt did (a refusal had to list every requirement, even when a subset already
  proved the budget impossible) failed correct answers. The oracle/null runs and the
  replayed regressions catch that class of bug offline.
- **Spend guards belong in the harness.** Live runs reserve a pessimistic cost
  estimate before every call and stop before crossing a cap; the full history of 16
  live runs cost $0.76.

## Status

Working end to end: type a project in the UI, get a verified parts list or an
explanation of why it can't be built. The catalog is 42 hand-entered parts with
structured specs.

The catalog can also be served from Postgres (set `DATABASE_URL`). Filters are
indexed columns, keyword search runs over a trigram index, and a parity test checks
that both backends return the same parts in the same order across 126 searches.
Benchmarked at 100,000 synthetic parts (`python -m app.catalog.bench`, local Docker):

| | Median |
|---|---|
| Keyword, category, price and interface searches (20 results) | 2–7 ms |
| Slowest search measured (`time of flight`, ~4,800 matches sorted by price) | 14 ms |
| Lookup by id, uncached | 1.6 ms |
| Full load, or reload with prune | 52 s, 59 s |

Not done yet: semantic search with pgvector.

## Deployment

The frontend is a static site on Netlify (`netlify.toml`); the API runs on Render's
free plan (`render.yaml`), which sleeps when idle and wakes on the first request. The
page calls the API directly at `VITE_API_URL`.

Live designs spend real API credits, so the public demo is limited (`app/demo.py`):

- The page offers saved examples, real answers from an eval run bundled into the
  frontend (`python -m evals.examples <run>` rebuilds them). They cost nothing and show
  even while the API is waking up.
- Live designs are capped at $0.25 of estimated spend per day, $2 in total, 5 per
  visitor per hour, and 2 at a time. Before each model call the meter prices it at
  its worst case (full output, pessimistic input) and stops the design if that could
  take it past $0.03, about 10x a typical one; a failed call is charged at that worst
  case. A design starts only if the spend so far, plus $0.03 for every design already
  running, stays under the caps.
- These limits live in memory and reset when the free service restarts. The backstop
  is a spend limit on the API key's workspace in the Anthropic Console, which caps
  each month rather than the demo's lifetime; ending the demo means revoking the key.

## Repo layout

```
backend/    FastAPI app (Python 3.12): models, catalog, agent, tools, verifier; evals runner
frontend/   React 19 + TypeScript (Vite)
catalog/    seed_parts.json: the parts catalog with structured specs
evals/      eval cases, reference answers, regressions, run history
```

Deployment is configured by `render.yaml` (API) and `netlify.toml` (frontend) at the
repo root.

## Running locally (Windows, PowerShell)

Prerequisites: [uv](https://docs.astral.sh/uv/) (installs Python 3.12 for you) and
Node 24+. Docker Desktop is only needed for Postgres, which is optional: without
`DATABASE_URL` the app reads `catalog/seed_parts.json`.

```powershell
copy .env.example .env          # then put your Anthropic API key in .env

# Backend: http://localhost:8000 (interactive docs at /docs)
cd backend
uv sync
uv run uvicorn app.main:app --reload

# Frontend: http://localhost:5173 (in a second terminal)
cd frontend
npm install
npm run dev
```

To serve the catalog from Postgres instead, set `DATABASE_URL` in `.env` (see
`.env.example`), then create the schema and load the parts before starting the API.
Rerun the load after editing `seed_parts.json`; `--prune` also removes parts no longer
in the file.

```powershell
docker compose up -d
cd backend
uv run alembic upgrade head
uv run python -m app.catalog.load
```

## Checks

CI runs these on pushes to `main` and on pull requests. None of them call the API.

```powershell
cd backend
uv run ruff check app evals tests; uv run ruff format --check app evals tests
uv run mypy app evals tests; uv run pytest

Set-Location ../frontend
npm test; npm run lint; npm run build
```

The Postgres catalog tests are skipped unless `TEST_DATABASE_URL` points at a
database whose name ends in `_test`. They wipe it, so never use the app's database.
With the Docker container running, from the repo root:

```powershell
docker compose exec postgres createdb -U partscout partscout_test
Set-Location backend
$env:TEST_DATABASE_URL = "postgresql://partscout:partscout-dev-password@localhost:5432/partscout_test"
uv run pytest tests/test_catalog_postgres.py
```

`python -m app.catalog.bench` times the Postgres catalog at 100k synthetic parts in a
database ending in `_bench` (its docstring has the commands; `--explain` prints plans).

Evals (from `backend/`):

```powershell
uv run python -m evals.run                 # offline: replays reference answers, 23/23
uv run python -m evals.run --mode null     # offline: never answers, 0/23
uv run python -m evals.replay              # offline: re-scores saved live runs
uv run python -m evals.run --mode live --max-cost 0.25   # real API calls (~$0.07)
```
