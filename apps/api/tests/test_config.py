import pytest
from pydantic import ValidationError

from src.core.config import AUTH_SECRET_MIN_LENGTH, AUTH_SECRET_TOO_SHORT, CORS_WILDCARD_REJECTED, Settings


def _settings(auth_secret: str, **overrides) -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://u:p@localhost/db",
        job_secret_key="k",
        auth_secret=auth_secret,
        redis_url="redis://localhost",
        **overrides,
    )


def test_short_auth_secret_is_rejected():
    with pytest.raises(ValidationError, match=AUTH_SECRET_TOO_SHORT.replace("(", r"\(").replace(")", r"\)")):
        _settings("changeme")


def test_auth_secret_at_the_minimum_length_is_accepted():
    assert _settings("x" * AUTH_SECRET_MIN_LENGTH).auth_secret.get_secret_value() == "x" * AUTH_SECRET_MIN_LENGTH


def test_rejected_auth_secret_is_not_echoed_in_the_validation_error():
    with pytest.raises(ValidationError) as exc:
        _settings("short-secret-xyz")
    assert "short-secret-xyz" not in str(exc.value)


@pytest.mark.parametrize(
    "origins", [["*"], ["https://ui.example.com", " * "], ["*/"], ["https://ui.example.com", " *// "]]
)
def test_wildcard_cors_origin_is_rejected(origins):
    # With allow_credentials, a "*" entry makes Starlette echo any Origin back, so any site could read
    # cookie-authenticated responses.
    with pytest.raises(ValidationError) as exc:
        _settings("x" * AUTH_SECRET_MIN_LENGTH, cors_origins=origins)
    assert CORS_WILDCARD_REJECTED in str(exc.value)


def test_explicit_cors_origins_are_accepted():
    s = _settings("x" * AUTH_SECRET_MIN_LENGTH, cors_origins=["https://ui.example.com"])
    assert s.cors_origins == ["https://ui.example.com"]


@pytest.mark.parametrize(
    "origins,expected",
    [
        (["https://ui.example.com/"], ["https://ui.example.com"]),
        (["https://ui.example.com///", " http://localhost:3000/ "], ["https://ui.example.com", "http://localhost:3000"]),
    ],
)
def test_cors_origins_trailing_slash_is_normalised(origins, expected):
    # Browsers send Origin without a trailing slash, so a slashed entry would refuse every
    # preflight; emailed links built on it would contain a double slash.
    s = _settings("x" * AUTH_SECRET_MIN_LENGTH, cors_origins=origins)
    assert s.cors_origins == expected
