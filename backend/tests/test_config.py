import pytest

from app.config import Settings


@pytest.mark.parametrize(
    "raw",
    [
        '["https://partscoutdemo.netlify.app/"]',
        "https://partscoutdemo.netlify.app/",
        "https://partscoutdemo.netlify.app",
        " https://partscoutdemo.netlify.app , ",
    ],
)
def test_cors_origins_accept_common_forms(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("CORS_ORIGINS", raw)
    assert Settings().cors_origins == ["https://partscoutdemo.netlify.app"]


def test_cors_origins_comma_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "https://a.netlify.app, http://localhost:5173/")
    assert Settings().cors_origins == ["https://a.netlify.app", "http://localhost:5173"]
