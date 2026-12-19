import pytest

from app.config import Settings

NETLIFY = "https://partscoutdemo.netlify.app"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('["https://partscoutdemo.netlify.app/"]', [NETLIFY]),
        ("https://partscoutdemo.netlify.app/", [NETLIFY]),
        ("https://partscoutdemo.netlify.app", [NETLIFY]),
        (" https://partscoutdemo.netlify.app , ", [NETLIFY]),
        (
            "https://a.netlify.app, http://localhost:5173/",
            ["https://a.netlify.app", "http://localhost:5173"],
        ),
    ],
)
def test_cors_origins_accept_common_forms(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: list[str]
) -> None:
    monkeypatch.setenv("CORS_ORIGINS", raw)
    assert Settings().cors_origins == expected
