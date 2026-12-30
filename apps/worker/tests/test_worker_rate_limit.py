"""Direct tests for the worker's rate-limit helpers, which the reader tests only reached through a job."""

import httpx
import pytest

from _rate_limit import (
    MAX_RETRY_AFTER_SECONDS,
    has_rate_limit_headers,
    primary_limit_wait_seconds,
)

NOW = 1_000_000.0


@pytest.fixture()
def frozen_now(monkeypatch):
    monkeypatch.setattr("_rate_limit.time.time", lambda: NOW)


def _response(status: int, **headers: str) -> httpx.Response:
    return httpx.Response(status, headers=headers)


def test_a_403_with_a_wait_hint_is_a_rate_limit():
    assert has_rate_limit_headers(_response(403, **{"Retry-After": "30"})) is True
    assert has_rate_limit_headers(_response(403, **{"X-RateLimit-Remaining": "0"})) is True


def test_a_403_without_a_wait_hint_is_a_permission_refusal():
    assert has_rate_limit_headers(_response(403)) is False
    assert has_rate_limit_headers(_response(403, **{"X-RateLimit-Remaining": "12"})) is False


def test_the_primary_limit_wait_is_only_asked_of_a_spent_quota(frozen_now):
    spent = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + 90)}

    assert primary_limit_wait_seconds(_response(200, **spent)) is None
    assert primary_limit_wait_seconds(_response(500, **spent)) is None


def test_a_secondary_limit_that_sends_retry_after_is_not_a_primary_wait(frozen_now):
    assert primary_limit_wait_seconds(
        _response(429, **{"Retry-After": "30", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + 90)})
    ) is None


def test_a_quota_that_is_not_spent_has_no_primary_wait(frozen_now):
    assert primary_limit_wait_seconds(
        _response(429, **{"X-RateLimit-Remaining": "12", "X-RateLimit-Reset": str(NOW + 90)})
    ) is None


def test_no_reset_or_an_unreadable_one_has_no_primary_wait(frozen_now):
    assert primary_limit_wait_seconds(_response(429, **{"X-RateLimit-Remaining": "0"})) is None
    assert primary_limit_wait_seconds(
        _response(429, **{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "soon"})
    ) is None


def test_a_reset_within_one_retry_cap_is_slept_on_in_line(frozen_now):
    spent = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + MAX_RETRY_AFTER_SECONDS)}

    assert primary_limit_wait_seconds(_response(429, **spent)) is None
    assert primary_limit_wait_seconds(_response(403, **spent)) is None


@pytest.mark.parametrize("status", [403, 429])
def test_a_reset_beyond_one_retry_cap_gives_the_wait_to_hold_the_job(frozen_now, status):
    resp = _response(status, **{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + 90)})

    assert primary_limit_wait_seconds(resp) == pytest.approx(90.0)
