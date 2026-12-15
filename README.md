<img src="assets/icon.svg" width="64" height="64" alt="">

# PartScout

Describe a hardware project in plain English ("a quadruped robot that walks and
avoids obstacles, under $250") and get back a complete, verified parts list:
real parts, quantities, prices, links, the reasoning behind each choice, wiring
notes, and warnings.

**The AI proposes, deterministic code verifies.** An LLM agent understands the
project and picks parts from a structured catalog; plain code checks power,
voltage, interfaces, and budget, and sends specific failures back to the agent
until the design passes.

> Status: phase 4. Type a project, get a parts list chosen from the catalog by a
> Claude tool-use agent and checked by a deterministic verifier (power budget,
> voltages, interfaces, logic levels, budget) that sends failures back for revision.
> An eval suite (`evals/`) scores the agent on 15 projects with deterministic checks.

## Architecture

```
 React (Vite)  ──/api──▶  FastAPI  ──▶  Agent loop  ◀──▶  Claude (tool use)
                            │             │
                            │             ├─ search_parts / get_part ──▶ Catalog
                            │             └─ submit_design ──▶ Verifier
                            │                                   │ failures
                            │             ◀─────────────────────┘
                            └──▶ Catalog: seed JSON now, Postgres + pgvector next
```

## Repo layout

```
backend/    FastAPI app (Python 3.12): models, catalog, agent, tools, verifier
frontend/   React + TypeScript (Vite)
catalog/    seed_parts.json: hand-entered starter catalog with structured specs
evals/      evaluation suite (phase 4)
infra/      Terraform (phase 5)
```

## Running locally (Windows, PowerShell)

Prerequisites: [uv](https://docs.astral.sh/uv/) (manages Python 3.12),
Node 20+, and Docker Desktop (for Postgres).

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

# Postgres (not used by the app yet)
docker compose up -d
```

## Checks

```powershell
cd backend;  uv run pytest; uv run ruff check .; uv run mypy app tests
cd frontend; npm test; npm run lint; npm run build
```
