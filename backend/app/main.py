"""FastAPI app and routes."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from typing import Annotated

import anthropic
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware

from app import agent
from app.catalog import Catalog, open_catalog
from app.config import settings
from app.demo import DemoLimit, SpendGuard
from app.models import Category, DesignRequest, DesignResult, Part

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="PartScout", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@cache
def get_catalog() -> Catalog:
    """Open the catalog once, on first use: Postgres when DATABASE_URL is set, else the
    JSON file. Tests override this dependency."""
    return open_catalog()


CatalogDep = Annotated[Catalog, Depends(get_catalog)]


def make_guard() -> SpendGuard | None:
    if not settings.demo_limited:
        return None
    return SpendGuard(
        model=settings.anthropic_model,
        daily_cap_usd=settings.demo_daily_cap_usd,
        total_cap_usd=settings.demo_total_cap_usd,
        run_cap_usd=settings.demo_run_cap_usd,
        runs_per_hour=settings.demo_runs_per_hour,
        max_concurrent=settings.demo_max_concurrent,
    )


# Built at import, so a misconfigured deploy (e.g. a model with no price) fails to start.
guard = make_guard()


def visitor_of(request: Request) -> str:
    # Behind the host's proxy the client is the first X-Forwarded-For entry. It can be
    # spoofed, so the per-visitor limit is a courtesy; the spend caps are the real bound.
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/parts")
def list_parts(
    catalog: CatalogDep,
    category: Category | None = None,
    q: str | None = None,
    max_price_usd: Annotated[float | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[Part]:
    return catalog.search(category=category, query=q, max_price_usd=max_price_usd, limit=limit)


@app.get("/parts/{part_id}")
def get_part(part_id: str, catalog: CatalogDep) -> Part:
    part = catalog.get(part_id)
    if part is None:
        raise HTTPException(status_code=404, detail=f"no part with id {part_id!r}")
    return part


@app.post("/designs")
def create_design(request: DesignRequest, catalog: CatalogDep, http: Request) -> DesignResult:
    if guard is None:
        with _design_errors():
            return agent.run_design(request, catalog)
    try:
        guard.admit(visitor_of(http))
    except DemoLimit as exc:
        raise HTTPException(status_code=exc.status, detail=f"Not started: {exc}") from exc
    client = None
    try:
        try:
            # No SDK retries: each retry would be a model call the meter never saw.
            client = guard.meter(agent.default_client(max_retries=0))
        except anthropic.AnthropicError as exc:
            raise HTTPException(status_code=503, detail=f"LLM client error: {exc}") from exc
        with _design_errors():
            return agent.run_design(request, catalog, client=client)
    finally:
        guard.settle(client.spent_usd if client is not None else 0.0)


@contextmanager
def _design_errors() -> Iterator[None]:
    """Turn a failed design run into an HTTP error."""
    try:
        yield
    except DemoLimit as exc:
        raise HTTPException(status_code=exc.status, detail=f"Stopped: {exc}") from exc
    except agent.AgentError as exc:
        raise HTTPException(status_code=422, detail=f"Couldn't design this: {exc}") from exc
    except anthropic.AuthenticationError as exc:
        raise HTTPException(
            status_code=503, detail="Anthropic API key is missing or invalid; check .env"
        ) from exc
    except anthropic.RateLimitError as exc:
        raise HTTPException(status_code=429, detail="Rate limited by the LLM API") from exc
    except anthropic.APIStatusError as exc:
        raise HTTPException(status_code=502, detail=f"LLM API error: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise HTTPException(status_code=502, detail="Couldn't reach the LLM API") from exc
    except anthropic.AnthropicError as exc:
        # e.g. the client can't be built because no credentials are configured
        raise HTTPException(status_code=503, detail=f"LLM client error: {exc}") from exc
