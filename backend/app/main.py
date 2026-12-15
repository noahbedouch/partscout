"""FastAPI app and routes."""

import logging
from typing import Annotated

import anthropic
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from app import agent
from app.catalog import Catalog
from app.config import settings
from app.models import Category, DesignRequest, DesignResult, Part

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="PartScout", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

_catalog: Catalog | None = None


def get_catalog() -> Catalog:
    """Load the catalog once, on first use. Tests override this dependency."""
    global _catalog
    if _catalog is None:
        _catalog = Catalog.from_json(settings.catalog_path)
    return _catalog


CatalogDep = Annotated[Catalog, Depends(get_catalog)]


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
def create_design(request: DesignRequest, catalog: CatalogDep) -> DesignResult:
    try:
        return agent.run_design(request, catalog)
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
