"""Tests for GitHubClient.request."""
from unittest.mock import MagicMock, call, patch

import httpx
import pytest

from src.services.github_client import GitHubClient, github_error, list_owner_repos


@pytest.fixture()
def client():
    # Pass base_url directly so the test doesn't need a DB connection
    yield GitHubClient(token="ghp_test", base_url="https://api.github.com")


def _make_response(
    status_code: int,
    json_body: dict | list | None = None,
    text: str = "{}",
    link: str = "",
    headers: dict | None = None,
):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.text = text if json_body is None else str(json_body)
    resp.json.return_value = json_body if json_body is not None else {}
    resp.headers = {**({"Link": link} if link else {}), **(headers or {})}
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error", request=MagicMock(), response=resp
        )
    return resp


class TestSingleClient:
    """httpx.Client is instantiated once outside the retry loop."""

    def test_one_client_per_request_call(self, client):
        ok_resp = _make_response(200, {"id": 1})
        with patch("src.services.github_client.httpx.Client") as mock_client_cls:
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.return_value = ok_resp
            mock_client_cls.return_value = mock_ctx

            result = client.request("GET", "/repos/acme/api")

        # Client constructor called exactly once regardless of retries
        mock_client_cls.assert_called_once_with(timeout=20)
        assert result == {"id": 1}

    def test_retries_reuse_same_client(self, client):
        """On a 429, the second attempt should use the same client instance."""
        resp_429 = _make_response(429)
        resp_429.raise_for_status = MagicMock()  # 429 is not raise_for_status'd immediately
        ok_resp = _make_response(200, {"ok": True})

        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = [resp_429, ok_resp]
            mock_client_cls.return_value = mock_ctx

            result = client.request("GET", "/test")

        mock_client_cls.assert_called_once()
        assert result == {"ok": True}


class TestExhaustedRetries:
    """Exhausted retries must raise, not return None."""

    def test_request_error_raises_after_three_attempts(self, client):
        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = httpx.RequestError("connection failed")
            mock_client_cls.return_value = mock_ctx

            with pytest.raises(httpx.RequestError):
                client.request("GET", "/test")

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_a_write_that_timed_out_is_attempted_once(self, client, method):
        # The timeout can hit after GitHub applied the write; re-sending would duplicate a comment / review / PR.
        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = httpx.ReadTimeout("slow")
            mock_client_cls.return_value = mock_ctx

            with pytest.raises(httpx.ReadTimeout):
                client.request(method, "/test", json={})

        assert mock_ctx.request.call_count == 1

    def test_a_write_is_retried_when_the_connection_was_never_established(self, client):
        ok_resp = _make_response(200, {"data": "hello"})
        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = [httpx.ConnectError("refused"), ok_resp]
            mock_client_cls.return_value = mock_ctx

            assert client.request("POST", "/test", json={}) == {"data": "hello"}

        assert mock_ctx.request.call_count == 2

    def test_success_on_second_attempt_returns_value(self, client):
        err_resp = _make_response(429)
        err_resp.raise_for_status = MagicMock()
        ok_resp = _make_response(200, {"data": "hello"})

        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = [err_resp, ok_resp]
            mock_client_cls.return_value = mock_ctx

            result = client.request("GET", "/test")

        assert result == {"data": "hello"}

    def test_retries_on_secondary_rate_limit_403_then_succeeds(self, client):
        # GitHub's secondary/abuse rate limit commonly returns 403 (not 429), often with
        # a Retry-After header.
        rate_limited = _make_response(403, headers={"Retry-After": "1"})
        ok_resp = _make_response(200, {"data": "hello"})

        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = [rate_limited, ok_resp]
            mock_client_cls.return_value = mock_ctx

            result = client.request("GET", "/test")

        assert result == {"data": "hello"}

    def test_retries_on_x_ratelimit_remaining_zero_403_then_succeeds(self, client):
        rate_limited = _make_response(403, headers={"X-RateLimit-Remaining": "0"})
        ok_resp = _make_response(200, {"data": "hello"})

        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = [rate_limited, ok_resp]
            mock_client_cls.return_value = mock_ctx

            result = client.request("GET", "/test")

        assert result == {"data": "hello"}

    def test_does_not_retry_a_plain_permission_denied_403(self, client):
        # A genuine permission-denied 403 (token lacks scope) has neither Retry-After nor
        # X-RateLimit-Remaining: 0 -- must still surface immediately, not be mistaken for
        # a rate limit and retried away.
        forbidden = _make_response(403)

        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep") as mock_sleep,
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.return_value = forbidden
            mock_client_cls.return_value = mock_ctx

            with pytest.raises(httpx.HTTPStatusError):
                client.request("GET", "/test")

        mock_sleep.assert_not_called()
        assert mock_ctx.request.call_count == 1


class TestSharedRetryPolicy:
    """GitHubClient follows the checks package's retry policy (checks.github_checks.retry_delay)."""

    @staticmethod
    def _run(client, method, responses, path="/test"):
        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep") as mock_sleep,
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.request.side_effect = responses
            mock_client_cls.return_value = mock_ctx
            try:
                result = client.request(method, path)
            except httpx.HTTPStatusError:
                result = None
        return result, mock_sleep, mock_ctx.request.call_count

    def test_honours_retry_after_instead_of_a_fixed_backoff(self, client):
        limited = _make_response(403, headers={"Retry-After": "30"})
        limited.raise_for_status = MagicMock()
        result, sleep, calls = self._run(client, "GET", [limited, _make_response(200, {"ok": True})])
        assert result == {"ok": True} and calls == 2
        sleep.assert_called_once_with(30.0)

    def test_retries_a_transient_5xx_on_a_get(self, client):
        bad_gateway = _make_response(502)
        result, sleep, calls = self._run(client, "GET", [bad_gateway, _make_response(200, {"ok": True})])
        assert result == {"ok": True} and calls == 2
        sleep.assert_called_once_with(1)  # exponential backoff for a 5xx with no headers

    def test_does_not_retry_a_5xx_on_a_write(self, client):
        # The gateway may have failed after GitHub applied the write; replaying it could double-apply.
        result, sleep, calls = self._run(client, "POST", [_make_response(502), _make_response(200, {"ok": True})])
        assert result is None and calls == 1
        sleep.assert_not_called()

    def test_retries_a_rate_limited_write(self, client):
        limited = _make_response(429, headers={"Retry-After": "5"})
        limited.raise_for_status = MagicMock()
        result, sleep, calls = self._run(client, "POST", [limited, _make_response(200, {"ok": True})])
        assert result == {"ok": True} and calls == 2
        sleep.assert_called_once_with(5.0)

    def test_does_not_wait_for_a_primary_quota_that_resets_far_away(self, client):
        import time as _time

        spent = _make_response(
            403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(_time.time() + 3000))}
        )
        result, sleep, calls = self._run(client, "GET", [spent, _make_response(200, {"ok": True})])
        assert result is None and calls == 1
        sleep.assert_not_called()


class TestGithubError:
    def test_appends_github_message_body_to_detail(self):
        resp = _make_response(403, {"message": "Resource not accessible by integration"})
        exc = httpx.HTTPStatusError("error", request=MagicMock(), response=resp)
        result = github_error(exc)
        assert result.status_code == 400
        assert result.detail == "GitHub API error: 403: Resource not accessible by integration"

    def test_bare_status_when_body_has_no_message(self):
        resp = _make_response(404, {})
        exc = httpx.HTTPStatusError("error", request=MagicMock(), response=resp)
        assert github_error(exc).detail == "GitHub API error: 404"

    def test_bare_status_when_body_is_not_json(self):
        resp = _make_response(500, text="<html>oops</html>")
        resp.json.side_effect = ValueError("not json")
        exc = httpx.HTTPStatusError("error", request=MagicMock(), response=resp)
        assert github_error(exc).detail == "GitHub API error: 500"

    def test_request_error_maps_to_503(self):
        result = github_error(httpx.RequestError("boom"))
        assert result.status_code == 503


class TestRequestPaginated:
    def test_follows_link_header_across_pages(self, client):
        page1 = _make_response(
            200, [{"id": 1}], link='<https://api.github.com/repos/acme/x?page=2>; rel="next"'
        )
        page2 = _make_response(200, [{"id": 2}])

        with patch("src.services.github_client.httpx.Client") as mock_client_cls:
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.side_effect = [page1, page2]
            mock_client_cls.return_value = mock_ctx

            result = client.request_paginated("/repos/acme/x")

        assert result == [{"id": 1}, {"id": 2}]
        assert mock_ctx.get.call_count == 2

    def test_max_items_stops_following_pages_and_cuts_the_result(self, client):
        page1 = _make_response(
            200, [{"id": 1}, {"id": 2}], link='<https://api.github.com/repos/acme/x?page=2>; rel="next"'
        )
        page2 = _make_response(200, [{"id": 3}])

        with patch("src.services.github_client.httpx.Client") as mock_client_cls:
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.side_effect = [page1, page2]
            mock_client_cls.return_value = mock_ctx

            result = client.request_paginated("/repos/acme/x", max_items=2)

        assert result == [{"id": 1}, {"id": 2}]
        assert mock_ctx.get.call_count == 1

    def test_max_items_cuts_a_first_page_that_alone_exceeds_it(self, client):
        page1 = _make_response(
            200, [{"id": 1}, {"id": 2}, {"id": 3}], link='<https://api.github.com/repos/acme/x?page=2>; rel="next"'
        )

        with patch("src.services.github_client.httpx.Client") as mock_client_cls:
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.side_effect = [page1]
            mock_client_cls.return_value = mock_ctx

            result = client.request_paginated("/repos/acme/x", max_items=2)

        assert result == [{"id": 1}, {"id": 2}]
        assert mock_ctx.get.call_count == 1

    def test_max_items_reached_on_a_later_page_stops_there(self, client):
        page1 = _make_response(
            200, [{"id": 1}], link='<https://api.github.com/repos/acme/x?page=2>; rel="next"'
        )
        page2 = _make_response(
            200, [{"id": 2}, {"id": 3}], link='<https://api.github.com/repos/acme/x?page=3>; rel="next"'
        )
        page3 = _make_response(200, [{"id": 4}])

        with patch("src.services.github_client.httpx.Client") as mock_client_cls:
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.side_effect = [page1, page2, page3]
            mock_client_cls.return_value = mock_ctx

            result = client.request_paginated("/repos/acme/x", max_items=2)

        assert result == [{"id": 1}, {"id": 2}]
        assert mock_ctx.get.call_count == 2

    def test_retries_on_429_then_succeeds(self, client):
        resp_429 = _make_response(429)
        resp_429.raise_for_status = MagicMock()
        ok_resp = _make_response(200, [{"id": 1}])

        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.side_effect = [resp_429, ok_resp]
            mock_client_cls.return_value = mock_ctx

            result = client.request_paginated("/repos/acme/x")

        assert result == [{"id": 1}]

    def test_retries_on_secondary_rate_limit_403_then_succeeds(self, client):
        rate_limited = _make_response(403, headers={"Retry-After": "1"})
        ok_resp = _make_response(200, [{"id": 1}])

        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.side_effect = [rate_limited, ok_resp]
            mock_client_cls.return_value = mock_ctx

            result = client.request_paginated("/repos/acme/x")

        assert result == [{"id": 1}]

    def test_raises_after_exhausted_retries_on_request_error(self, client):
        with (
            patch("src.services.github_client.httpx.Client") as mock_client_cls,
            patch("src.services.github_client.time.sleep"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.side_effect = httpx.RequestError("connection failed")
            mock_client_cls.return_value = mock_ctx

            with pytest.raises(httpx.RequestError):
                client.request_paginated("/repos/acme/x")

    def test_raises_on_http_status_error(self, client):
        with patch("src.services.github_client.httpx.Client") as mock_client_cls:
            mock_ctx = MagicMock()
            mock_ctx.__enter__ = MagicMock(return_value=mock_ctx)
            mock_ctx.__exit__ = MagicMock(return_value=False)
            mock_ctx.get.return_value = _make_response(404)
            mock_client_cls.return_value = mock_ctx

            with pytest.raises(httpx.HTTPStatusError):
                client.request_paginated("/repos/acme/x")


class TestListOwnerRepos:
    """Which repo-list request each kind of owner sends. GitHub answers 422 when `type` is combined
    with `affiliation` on /user/repos, and nothing else in the suite looked at those parameters."""

    @staticmethod
    def _forbidden():
        request = httpx.Request("GET", "https://api.github.com/installation/repositories")
        return httpx.HTTPStatusError(
            "forbidden", request=request, response=httpx.Response(403, request=request)
        )

    def test_a_personal_account_with_a_pat_falls_back_to_a_valid_user_repos_query(self):
        fake = MagicMock()
        fake.request_paginated.side_effect = [self._forbidden(), [{"name": "dotfiles"}]]

        repos = list_owner_repos(fake, "octocat", "User")

        assert repos == [{"name": "dotfiles"}]
        assert fake.request_paginated.call_args_list == [
            call("/installation/repositories", items_key="repositories"),
            call("/user/repos", params={"affiliation": "owner", "sort": "pushed"}),
        ]

    def test_a_personal_account_with_an_installation_token_never_hits_user_repos(self):
        fake = MagicMock()
        fake.request_paginated.return_value = [{"name": "dotfiles"}]

        list_owner_repos(fake, "octocat", "User")

        fake.request_paginated.assert_called_once_with("/installation/repositories", items_key="repositories")

    def test_an_org_still_lists_with_type_all_which_is_valid_on_the_org_endpoint(self):
        fake = MagicMock()
        fake.request_paginated.return_value = []

        list_owner_repos(fake, "acme", "Organization")

        fake.request_paginated.assert_called_once_with("/orgs/acme/repos", params={"type": "all", "sort": "pushed"})


# --- rate-limit refusals are not permission refusals (#2515) ---------------


def _real_response(status: int, *, headers: dict | None = None, body: str = "") -> httpx.Response:
    return httpx.Response(status, headers=headers or {}, text=body, request=httpx.Request("GET", "https://api.github.com"))


def test_a_spent_quota_names_the_reset_time_instead_of_a_permission():
    from src.services.github_client import rate_limit_message

    resp = _real_response(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1900000000"})
    message = rate_limit_message(resp)
    assert message is not None and message.startswith("GitHub rate limit reached")
    assert "try again after " in message and message.endswith(" UTC")


def test_a_secondary_limit_with_retry_after_also_gets_a_reset_time():
    from src.services.github_client import rate_limit_message

    message = rate_limit_message(_real_response(403, headers={"Retry-After": "60"}))
    assert message is not None and "try again after " in message and message.endswith(" UTC")


def test_an_unlabelled_secondary_limit_still_does_not_look_like_a_permission_issue():
    from src.services.github_client import rate_limit_message

    message = rate_limit_message(_real_response(403, body='{"message": "You have exceeded a secondary rate limit"}'))
    assert message == "GitHub rate limit reached; try again in a few minutes"


def test_unreadable_reset_headers_fall_back_to_a_vague_wait():
    from src.services.github_client import rate_limit_message

    # A header that is not a number is ignored rather than raising; with no usable time, the message stays vague.
    assert rate_limit_message(
        _real_response(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "soon"})
    ) == "GitHub rate limit reached; try again in a few minutes"
    assert rate_limit_message(
        _real_response(403, headers={"Retry-After": "soon"})
    ) == "GitHub rate limit reached; try again in a few minutes"


@pytest.mark.parametrize("status", [401, 403, 404, 429])
def test_other_refusals_are_not_rate_limit_messages(status):
    from src.services.github_client import rate_limit_message

    # A bare 403 (no rate-limit header, no message) stays a permission problem; a 429 is never a 403.
    assert rate_limit_message(_real_response(status)) is None
