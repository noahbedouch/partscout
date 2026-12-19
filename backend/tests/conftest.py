from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.catalog import Catalog, MemoryCatalog
from app.config import settings
from app.main import app, get_catalog


@pytest.fixture(scope="session")
def catalog() -> MemoryCatalog:
    return MemoryCatalog.from_json(settings.catalog_path)


@pytest.fixture
def client(catalog: Catalog) -> Iterator[TestClient]:
    app.dependency_overrides[get_catalog] = lambda: catalog
    yield TestClient(app)
    app.dependency_overrides.clear()
