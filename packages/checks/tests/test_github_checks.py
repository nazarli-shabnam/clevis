"""Tests for individual GitHub security checks."""

import time
from unittest.mock import patch

import httpx
import pytest
from checks.hygiene_checks import DefaultBranchRequiresReview, DefaultBranchRulesetRequired

from checks.github_checks import (
    _MAX_PAGES,
    _MAX_RETRY_AFTER_SECONDS,
    BranchProtectionEnabled,
    CodeScanningCheck,
    DefaultBranchNoForcePushCheck,
    DependabotAlertsCheck,
    OrgMFARequired,
    PaginationTruncatedError,
    SecretScanningEnabled,
    _get,
    _get_all_pages,
)


def test_org_mfa_missing_field_returns_error():
    check = OrgMFARequired()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", lambda url, token: {"login": "acme"})
        result = check.run(owner="acme", token="tok")
    assert result["status"] == "error"


def test_org_mfa_not_applicable_for_personal_account():
    """A personal account has no MFA requirement setting; no GitHub call is made."""
    check = OrgMFARequired()

    def _fail_if_called(url, token):
        raise AssertionError("MFA check must not call GitHub for a personal account")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", _fail_if_called)
        result = check.run(owner="octocat", token="tok", account_type="User")
    assert result["status"] == "not_applicable"


def _ss(name, status=None, key=True):
    repo = {"name": name}
    if key:
        repo["security_and_analysis"] = {"secret_scanning": {"status": status}}
    return repo


def test_secret_scanning_null_security_and_analysis_is_unknown_not_disabled():
    # GitHub omits security_and_analysis for callers without repo admin; that is "can't tell".
    result = SecretScanningEnabled().run(
        owner="acme", token="tok", repos=[{"name": "demo", "security_and_analysis": None}]
    )
    assert result["status"] == "error"
    assert result["value"]["unknown"] == 1
    assert "repos" not in result["value"]


def test_secret_scanning_all_repos_omitting_the_field_is_error_not_fail():
    repos = [_ss("a", key=False), _ss("b", key=False)]
    result = SecretScanningEnabled().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"enabled": 0, "total": 0, "unknown": 2}


def test_secret_scanning_clean_result_from_partial_data_is_error():
    repos = [_ss("a", "enabled"), _ss("b", key=False)]
    result = SecretScanningEnabled().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"enabled": 1, "total": 1, "unknown": 1}


def test_secret_scanning_real_disabled_repo_still_fails_alongside_unknown():
    repos = [_ss("a", "enabled"), _ss("b", "disabled"), _ss("c", key=False)]
    result = SecretScanningEnabled().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"] == {"enabled": 1, "total": 2, "unknown": 1, "repos": ["b"]}


def test_secret_scanning_all_enabled_passes_without_unknown_key():
    result = SecretScanningEnabled().run(owner="acme", token="tok", repos=[_ss("a", "enabled")])
    assert result == {"status": "pass", "value": {"enabled": 1, "total": 1}}


def test_secret_scanning_empty_org_is_not_applicable():
    check = SecretScanningEnabled()
    result = check.run(owner="acme", token="tok", repos=[])
    assert result["status"] == "not_applicable"
    assert result["value"] == {"enabled": 0, "total": 0}


def test_branch_protection_empty_org_is_not_applicable():
    check = BranchProtectionEnabled()
    result = check.run(owner="acme", token="tok", repos=[])
    assert result["status"] == "not_applicable"
    assert result["value"] == {"checked": 0, "protected": 0, "unknown": 0}


def test_branch_protection_rate_limit_counts_as_unknown():
    check = BranchProtectionEnabled()
    repos = [{"name": "demo", "default_branch": "main"}]

    def fake_get(url, token):
        response = httpx.Response(403, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"]["unknown"] == 1


def test_branch_protection_5xx_counts_as_unknown_not_unprotected():
    # A transient 5xx must be "unknown", not "unprotected".
    check = BranchProtectionEnabled()
    repos = [{"name": "demo", "default_branch": "main"}]

    def fake_get(url, token):
        response = httpx.Response(500, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("server error", request=response.request, response=response)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"]["unknown"] == 1
    assert result["value"]["protected"] == 0


def test_branch_protection_network_error_counts_as_unknown():
    check = BranchProtectionEnabled()
    repos = [{"name": "demo", "default_branch": "main"}]

    def fake_get(url, token):
        raise httpx.ConnectError("network down", request=httpx.Request("GET", url))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"]["unknown"] == 1


def test_get_retries_on_transient_connection_error_then_succeeds():
    # A transient RequestError shouldn't fail the call outright.
    ok_response = httpx.Response(200, json={"login": "acme"}, request=httpx.Request("GET", "https://x/y"))
    call_count = 0

    def fake_get(url, headers):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise httpx.ConnectError("network down", request=httpx.Request("GET", url))
        return ok_response

    with patch("time.sleep"), patch("httpx.Client.get", side_effect=fake_get):
        result = _get("https://x/y", "tok")
    assert result == {"login": "acme"}
    assert call_count == 2


def test_get_retries_on_429_then_succeeds():
    request = httpx.Request("GET", "https://x/y")
    rate_limited = httpx.Response(429, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep"), patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        result = _get("https://x/y", "tok")
    assert result == {"login": "acme"}


def test_get_retries_on_secondary_rate_limit_403_then_succeeds():
    # GitHub's secondary rate limit returns 403 (not 429) with Retry-After.
    request = httpx.Request("GET", "https://x/y")
    rate_limited = httpx.Response(403, headers={"Retry-After": "1"}, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep"), patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        result = _get("https://x/y", "tok")
    assert result == {"login": "acme"}


def test_get_retries_on_5xx_then_succeeds():
    # A 5xx is presumed transient and retried.
    request = httpx.Request("GET", "https://x/y")
    server_error = httpx.Response(502, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([server_error, ok_response])

    with patch("time.sleep"), patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        result = _get("https://x/y", "tok")
    assert result == {"login": "acme"}


def test_get_honors_the_actual_retry_after_value_not_a_blind_backoff():
    # The Retry-After value itself must be honored, not a fixed 2**attempt.
    request = httpx.Request("GET", "https://x/y")
    rate_limited = httpx.Response(429, headers={"Retry-After": "5"}, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        result = _get("https://x/y", "tok")
    assert result == {"login": "acme"}
    mock_sleep.assert_called_once_with(5.0)


def test_get_caps_an_excessive_retry_after_value():
    request = httpx.Request("GET", "https://x/y")
    rate_limited = httpx.Response(429, headers={"Retry-After": "600"}, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        _get("https://x/y", "tok")
    mock_sleep.assert_called_once_with(_MAX_RETRY_AFTER_SECONDS)


def test_get_falls_back_to_ratelimit_reset_when_no_retry_after():
    # With no Retry-After, GitHub's docs say to wait until X-RateLimit-Reset (epoch seconds).
    request = httpx.Request("GET", "https://x/y")
    reset_at = time.time() + 30
    rate_limited = httpx.Response(
        429, headers={"X-RateLimit-Reset": str(int(reset_at))}, request=request
    )
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        result = _get("https://x/y", "tok")
    assert result == {"login": "acme"}
    slept = mock_sleep.call_args[0][0]
    assert 20 <= slept <= 30


def test_get_retries_quickly_when_ratelimit_reset_is_already_past():
    request = httpx.Request("GET", "https://x/y")
    rate_limited = httpx.Response(429, headers={"X-RateLimit-Reset": str(int(time.time() - 30))}, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        assert _get("https://x/y", "tok") == {"login": "acme"}
    mock_sleep.assert_called_once_with(1.0)


def test_get_ignores_a_malformed_ratelimit_reset_and_waits_the_cap():
    # A non-numeric X-RateLimit-Reset must not raise; it falls through to the cap.
    request = httpx.Request("GET", "https://x/y")
    rate_limited = httpx.Response(429, headers={"X-RateLimit-Reset": "soon"}, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        result = _get("https://x/y", "tok")
    assert result == {"login": "acme"}
    mock_sleep.assert_called_once_with(_MAX_RETRY_AFTER_SECONDS)


def test_get_waits_the_cap_for_a_ratelimit_with_no_usable_header():
    # A 429 with neither header waits the full documented minimum backoff.
    request = httpx.Request("GET", "https://x/y")
    rate_limited = httpx.Response(429, request=request)
    ok_response = httpx.Response(200, json={"login": "acme"}, request=request)
    responses = iter([rate_limited, ok_response])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        _get("https://x/y", "tok")
    mock_sleep.assert_called_once_with(_MAX_RETRY_AFTER_SECONDS)


@pytest.mark.parametrize("status", [403, 429])
def test_get_fails_fast_when_the_primary_quota_resets_far_in_the_future(status):
    # Quota spent with the reset ~40 min away: sleeping and retrying cannot succeed, so return at once.
    request = httpx.Request("GET", "https://x/y")
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time() + 2400))}
    calls = []

    def fake_get(url, **_kw):
        calls.append(url)
        return httpx.Response(status, headers=headers, request=request)

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=fake_get):
        with pytest.raises(httpx.HTTPStatusError):
            _get("https://x/y", "tok")
    assert len(calls) == 1
    mock_sleep.assert_not_called()


def test_get_still_waits_when_the_primary_quota_resets_within_the_cap():
    request = httpx.Request("GET", "https://x/y")
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time() + 20))}
    responses = iter([httpx.Response(403, headers=headers, request=request), httpx.Response(200, json={"ok": 1}, request=request)])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        assert _get("https://x/y", "tok") == {"ok": 1}
    assert mock_sleep.call_count == 1


def test_get_keeps_retrying_a_secondary_limit_even_with_a_far_reset():
    # Secondary limits send Retry-After; the quota headers alone mustn't turn them into fail-fast.
    request = httpx.Request("GET", "https://x/y")
    headers = {"Retry-After": "5", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time() + 2400))}
    responses = iter([httpx.Response(403, headers=headers, request=request), httpx.Response(200, json={"ok": 1}, request=request)])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        assert _get("https://x/y", "tok") == {"ok": 1}
    mock_sleep.assert_called_once_with(5.0)


def test_get_does_not_retry_a_plain_permission_denied_403():
    # A permission-denied 403 (no rate-limit headers) must surface immediately, not retry.
    request = httpx.Request("GET", "https://x/y")
    forbidden = httpx.Response(403, request=request)

    with (
        patch("time.sleep") as mock_sleep,
        patch("httpx.Client.get", return_value=forbidden) as mock_get,
    ):
        with pytest.raises(httpx.HTTPStatusError):
            _get("https://x/y", "tok")

    mock_sleep.assert_not_called()
    assert mock_get.call_count == 1


def test_get_gives_up_after_3_attempts_on_persistent_connection_error():
    def fake_get(url, headers):
        raise httpx.ConnectError("network down", request=httpx.Request("GET", url))

    with patch("time.sleep"), patch("httpx.Client.get", side_effect=fake_get) as mock_get:
        with pytest.raises(httpx.ConnectError):
            _get("https://x/y", "tok")
    assert mock_get.call_count == 3


# ── _get_all_pages pagination cap ────


def test_get_all_pages_follows_link_header_across_pages():
    def fake_get(url, headers):
        page = int(url.split("&page=")[-1]) if "&page=" in url else 1
        if page < 3:
            link = f'<https://x/y?per_page=100&page={page + 1}>; rel="next"'
            return httpx.Response(200, json=[{"id": page}], headers={"Link": link}, request=httpx.Request("GET", url))
        return httpx.Response(200, json=[{"id": page}], request=httpx.Request("GET", url))

    with patch("httpx.Client.get", side_effect=fake_get):
        results = _get_all_pages("https://x", "/y", "tok")
    assert results == [{"id": 1}, {"id": 2}, {"id": 3}]


def test_get_all_pages_picks_next_out_of_a_multi_relation_link_header():
    def fake_get(url, headers):
        if "page=2" in url:
            return httpx.Response(200, json=[{"id": 2}], request=httpx.Request("GET", url))
        link = '<https://x/y?page=1>; rel="prev", <https://x/y?page=2>; rel="next", <https://x/y?page=9>; rel="last"'
        return httpx.Response(200, json=[{"id": 1}], headers={"Link": link}, request=httpx.Request("GET", url))

    with patch("httpx.Client.get", side_effect=fake_get):
        assert _get_all_pages("https://x", "/y", "tok") == [{"id": 1}, {"id": 2}]


def test_get_all_pages_raises_instead_of_returning_a_partial_list_at_the_page_cap():
    call_count = 0

    def fake_get(url, headers):
        nonlocal call_count
        call_count += 1
        link = '<https://x/y?page=next>; rel="next"'
        return httpx.Response(200, json=[{"id": call_count}], headers={"Link": link}, request=httpx.Request("GET", url))

    with patch("httpx.Client.get", side_effect=fake_get):
        with pytest.raises(PaginationTruncatedError) as excinfo:
            _get_all_pages("https://x", "/y", "tok")

    # Stops at the cap even though the Link header is still present, and says what it had.
    assert call_count == _MAX_PAGES
    assert len(excinfo.value.results) == _MAX_PAGES
    assert excinfo.value.path == "/y"
    assert "exceeded" in str(excinfo.value)


def test_get_all_pages_does_not_raise_when_the_last_allowed_page_is_the_last_page():
    def fake_get(url, headers):
        page = int(url.split("&page=")[-1]) if "&page=" in url else 1
        if page < _MAX_PAGES:
            link = f'<https://x/y?per_page=100&page={page + 1}>; rel="next"'
            return httpx.Response(200, json=[{"id": page}], headers={"Link": link}, request=httpx.Request("GET", url))
        return httpx.Response(200, json=[{"id": page}], request=httpx.Request("GET", url))

    with patch("httpx.Client.get", side_effect=fake_get):
        results = _get_all_pages("https://x", "/y", "tok")
    assert len(results) == _MAX_PAGES


def test_force_push_check_raises_rather_than_passing_when_rulesets_exceed_the_page_cap():
    # Classic protection allows force pushes, so the ruleset listing decides. If that listing is
    # cut off at the page cap the answer is unknown -- it must not read as "no blocking rule".
    def fake_get(url, headers):
        link = '<https://x/rules?page=next>; rel="next"'
        return httpx.Response(200, json=[{"type": "update"}], headers={"Link": link}, request=httpx.Request("GET", url))

    with (
        patch("checks.github_checks._get", return_value={"allow_force_pushes": {"enabled": True}}),
        patch("httpx.Client.get", side_effect=fake_get),
    ):
        with pytest.raises(PaginationTruncatedError):
            DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=[{"name": "api", "default_branch": "main"}])


# ── DependabotAlertsCheck ────────────────────────────────────────────────────


def _paged(fake_get):
    """Adapt a ``fake_get(url, token)`` fake to the ``_get_all_pages(base_url, path, token)`` signature."""
    return lambda base_url, path, token, items_key=None: fake_get(f"{base_url}{path}", token)


def _two_page_alerts(first_page: list, second_page: list):
    """A ``httpx.Client.get`` fake serving ``first_page`` then ``second_page`` behind a Link header."""

    def fake_get(url, headers):
        if "page=2" in url:
            return httpx.Response(200, json=second_page, request=httpx.Request("GET", url))
        link = '<https://api.github.com/repos/acme/api/alerts?state=open&per_page=100&page=2>; rel="next"'
        return httpx.Response(200, json=first_page, headers={"Link": link}, request=httpx.Request("GET", url))

    return fake_get


def test_dependabot_counts_alerts_past_the_first_page():
    # 100 low alerts fill page 1; the only critical alert is on page 2. Reading just page 1 would
    # report "pass" for a repo that has an open critical alert.
    page1 = [{"security_advisory": {"severity": "low"}}] * 100
    page2 = [{"security_advisory": {"severity": "critical"}}]
    with patch("httpx.Client.get", side_effect=_two_page_alerts(page1, page2)):
        result = DependabotAlertsCheck().run(owner="acme", token="tok", repos=[{"name": "api"}])
    assert result["status"] == "fail"
    assert result["value"] == {"critical": 1, "high": 0, "medium": 0, "low": 100, "repos": ["api"]}


def test_code_scanning_counts_alerts_past_the_first_page():
    page1 = [{"number": n} for n in range(100)]
    page2 = [{"number": 100}, {"number": 101}]
    with patch("httpx.Client.get", side_effect=_two_page_alerts(page1, page2)):
        result = CodeScanningCheck().run(owner="acme", token="tok", repos=[{"name": "api"}])
    assert result["status"] == "fail"
    assert result["value"] == {"open": 102, "repos_with_alerts": 1, "total_repos": 1, "repos": ["api"]}


def test_alert_checks_classify_a_first_page_404_from_the_real_pager():
    # A 404 must reach the checks through the paginating helper the same way it did with the
    # single-page one: Dependabot treats it as an unreadable repo (unknown), code scanning as
    # never set up (not applicable). Neither is a pass.
    def fake_get(url, headers):
        return httpx.Response(404, json={"message": "Not Found"}, request=httpx.Request("GET", url))

    with patch("httpx.Client.get", side_effect=fake_get):
        dependabot = DependabotAlertsCheck().run(owner="acme", token="tok", repos=[{"name": "api"}])
        code_scanning = CodeScanningCheck().run(owner="acme", token="tok", repos=[{"name": "api"}])
    assert dependabot["status"] == "error"
    assert code_scanning["status"] == "not_applicable"


def test_dependabot_empty_org_is_not_applicable():
    check = DependabotAlertsCheck()
    result = check.run(owner="acme", token="tok", repos=[])
    assert result["status"] == "not_applicable"
    assert result["value"] == {"critical": 0, "high": 0, "medium": 0, "low": 0}


def test_dependabot_aggregates_severity_counts_across_repos():
    check = DependabotAlertsCheck()
    repos = [{"name": "api"}, {"name": "ui"}]
    responses = {
        "api": [{"security_advisory": {"severity": "critical"}}, {"security_advisory": {"severity": "low"}}],
        "ui": [{"security_advisory": {"severity": "high"}}],
    }

    def fake_get(url, token):
        for name, alerts in responses.items():
            if f"/{name}/dependabot/alerts" in url:
                return alerts
        raise AssertionError(f"unexpected url {url}")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"] == {"critical": 1, "high": 1, "medium": 0, "low": 1, "repos": ["api", "ui"]}


def test_dependabot_passes_when_no_critical_or_high():
    check = DependabotAlertsCheck()
    repos = [{"name": "api"}]

    def fake_get(url, token):
        return [{"security_advisory": {"severity": "low"}}]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "pass"


def _status_error(url, status, message=None):
    response = httpx.Response(
        status, request=httpx.Request("GET", url), json={"message": message} if message else None
    )
    return httpx.HTTPStatusError("error", request=response.request, response=response)


def test_dependabot_404_repo_is_unknown_not_zero_alerts():
    # A 404 means the repo can't be seen with this token (alerts turned off is a 403), so a clean
    # result is not a pass.
    def fake_get(url, token):
        raise _status_error(url, 404)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = DependabotAlertsCheck().run(owner="acme", token="tok", repos=[{"name": "api"}])
    assert result["status"] == "error"
    assert result["value"] == {"critical": 0, "high": 0, "medium": 0, "low": 0}


def test_dependabot_404_beside_a_clean_repo_is_error_and_beside_an_alert_still_fails():
    def clean_or_404(url, token):
        if "/hidden/" in url:
            raise _status_error(url, 404)
        return []

    def alert_or_404(url, token):
        if "/hidden/" in url:
            raise _status_error(url, 404)
        return [{"security_advisory": {"severity": "critical"}}]

    repos = [{"name": "hidden"}, {"name": "visible"}]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(clean_or_404))
        assert DependabotAlertsCheck().run(owner="acme", token="tok", repos=repos)["status"] == "error"
        mp.setattr("checks.github_checks._get_all_pages", _paged(alert_or_404))
        assert DependabotAlertsCheck().run(owner="acme", token="tok", repos=repos)["status"] == "fail"


def test_dependabot_alerts_turned_off_everywhere_is_not_applicable():
    def fake_get(url, token):
        raise _status_error(url, 403, "Dependabot alerts are disabled for this repository.")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = DependabotAlertsCheck().run(owner="acme", token="tok", repos=[{"name": "api"}, {"name": "ui"}])
    assert result["status"] == "not_applicable"


def test_dependabot_all_repos_forbidden_returns_error_not_false_pass():
    # A 403 from every repo (missing scope) must surface as "unknown", not "clear".
    check = DependabotAlertsCheck()
    repos = [{"name": "api"}, {"name": "ui"}]

    def fake_get(url, token):
        response = httpx.Response(403, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"


def test_dependabot_mixed_403_and_otherwise_clean_repos_reports_error_not_false_pass():
    # 403 means unknown, not zero: a clean result from only reachable repos isn't "pass".
    check = DependabotAlertsCheck()
    repos = [{"name": "forbidden"}, {"name": "clean"}]

    def fake_get(url, token):
        if "/forbidden/" in url:
            response = httpx.Response(403, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)
        return []

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"


def test_dependabot_mixed_403_and_a_real_alert_still_fails():
    # A "fail" from visible repos stays valid regardless of unknowns elsewhere.
    check = DependabotAlertsCheck()
    repos = [{"name": "forbidden"}, {"name": "vulnerable"}]

    def fake_get(url, token):
        if "/forbidden/" in url:
            response = httpx.Response(403, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)
        return [{"security_advisory": {"severity": "critical"}}]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"


def _check_cases():
    return [
        (DependabotAlertsCheck, "dependabot", {"security_advisory": {"severity": "critical"}}),
        (CodeScanningCheck, "code-scanning", {"number": 1}),
    ]


@pytest.mark.parametrize("failure", ["http_451", "truncated"])
@pytest.mark.parametrize("check_cls,segment,alert", _check_cases())
def test_one_odd_repo_does_not_error_the_whole_check(check_cls, segment, alert, failure):
    # An unexpected status or a truncated listing on one repo is "unknown" for that repo only;
    # the real findings on the others must still be reported.
    repos = [{"name": "odd"}, {"name": "vulnerable"}]

    def fake_get(url, token):
        if "/odd/" in url:
            if failure == "truncated":
                raise PaginationTruncatedError(url, [])
            response = httpx.Response(451, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("blocked", request=response.request, response=response)
        return [alert]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check_cls().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"]["repos"] == ["vulnerable"]


# ── CodeScanningCheck ────────────────────────────────────────────────────────


def test_code_scanning_empty_org_is_not_applicable():
    check = CodeScanningCheck()
    result = check.run(owner="acme", token="tok", repos=[])
    assert result["status"] == "not_applicable"
    assert result["value"] == {"open": 0, "repos_with_alerts": 0, "total_repos": 0}


def test_code_scanning_counts_open_alerts_and_affected_repos():
    check = CodeScanningCheck()
    repos = [{"name": "api"}, {"name": "ui"}]

    def fake_get(url, token):
        if "/api/" in url:
            return [{"number": 1}, {"number": 2}]
        return []

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"] == {"open": 2, "repos_with_alerts": 1, "total_repos": 2, "repos": ["api"]}


def test_code_scanning_404_on_every_repo_is_not_applicable_not_a_pass():
    # GitHub answers 404 ("no analysis found") when code scanning never ran: nothing is scanned,
    # so "no open alerts" must not count as a pass.
    def fake_get(url, token):
        raise _status_error(url, 404, "no analysis found")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = CodeScanningCheck().run(owner="acme", token="tok", repos=[{"name": "api"}, {"name": "ui"}])
    assert result["status"] == "not_applicable"
    assert result["value"] == {"open": 0, "repos_with_alerts": 0, "total_repos": 2}


def test_code_scanning_404_and_ghas_403_together_are_not_applicable():
    # The public repo without an analysis (404) and the private repo without GHAS (403) are both
    # "not set up", so they now agree instead of one passing and the other being skipped.
    def fake_get(url, token):
        if "/public/" in url:
            raise _status_error(url, 404, "no analysis found")
        raise _status_error(url, 403, "Advanced Security must be enabled for this repository to use code scanning.")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = CodeScanningCheck().run(owner="acme", token="tok", repos=[{"name": "public"}, {"name": "private"}])
    assert result["status"] == "not_applicable"


def test_code_scanning_404_repos_are_left_out_of_the_verdict_of_scanned_ones():
    def clean_or_404(url, token):
        if "/unscanned/" in url:
            raise _status_error(url, 404, "no analysis found")
        return []

    def alert_or_404(url, token):
        if "/unscanned/" in url:
            raise _status_error(url, 404, "no analysis found")
        return [{"number": 1}]

    repos = [{"name": "unscanned"}, {"name": "scanned"}]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(clean_or_404))
        assert CodeScanningCheck().run(owner="acme", token="tok", repos=repos)["status"] == "pass"
        mp.setattr("checks.github_checks._get_all_pages", _paged(alert_or_404))
        result = CodeScanningCheck().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"]["repos"] == ["scanned"]


def test_code_scanning_all_repos_forbidden_returns_error_not_false_pass():
    check = CodeScanningCheck()
    repos = [{"name": "api"}]

    def fake_get(url, token):
        response = httpx.Response(403, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"


def test_code_scanning_mixed_403_and_otherwise_clean_repos_reports_error_not_false_pass():
    # Same as the Dependabot equivalent: 403 means unknown, not zero.
    check = CodeScanningCheck()
    repos = [{"name": "forbidden"}, {"name": "clean"}]

    def fake_get(url, token):
        if "/forbidden/" in url:
            response = httpx.Response(403, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)
        return []

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"


def test_code_scanning_mixed_403_and_a_real_alert_still_fails():
    check = CodeScanningCheck()
    repos = [{"name": "forbidden"}, {"name": "vulnerable"}]

    def fake_get(url, token):
        if "/forbidden/" in url:
            response = httpx.Response(403, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)
        return [{"number": 1}]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"


# ── DefaultBranchNoForcePushCheck ────────────────────────────────────────────


def test_force_push_empty_org_is_not_applicable():
    check = DefaultBranchNoForcePushCheck()
    result = check.run(owner="acme", token="tok", repos=[])
    assert result["status"] == "not_applicable"
    assert result["value"] == {"repos_checked": 0, "force_push_allowed": 0, "unknown": 0}


def test_force_push_passes_when_disallowed():
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        # allow_force_pushes only lives on the /protection sub-resource.
        assert url.endswith("/repos/acme/api/branches/main/protection")
        return {"allow_force_pushes": {"enabled": False}}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "pass"
    assert result["value"] == {"repos_checked": 1, "force_push_allowed": 0, "unknown": 0}


def test_force_push_fails_when_allowed():
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        assert url.endswith("/repos/acme/api/branches/main/protection")
        return {"allow_force_pushes": {"enabled": True}}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", lambda base, path, token: [])  # no rulesets
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"] == {"repos_checked": 1, "force_push_allowed": 1, "unknown": 0, "repos": ["api"]}


def test_force_push_unprotected_branch_404_means_force_push_is_allowed():
    # A 404 ("Branch not protected") means force pushes are allowed, so "fail", not "error".
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        if url.endswith("/protection"):
            response = httpx.Response(404, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("not found", request=response.request, response=response)
        return {"name": "main"}  # the branch itself exists

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", lambda base, path, token: [])  # no rulesets
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"] == {"repos_checked": 1, "force_push_allowed": 1, "unknown": 0, "repos": ["api"]}


def test_force_push_protected_branch_with_unreadable_rules_is_unknown():
    # A non-admin token gets a 404 from /protection even when the branch is protected, so whether
    # force pushes are allowed is unknown, not a failure.
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        if url.endswith("/protection"):
            response = httpx.Response(404, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("not found", request=response.request, response=response)
        return {"name": "main", "protection": {"enabled": True}}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", lambda base, path, token: [])  # no rulesets
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"repos_checked": 0, "force_push_allowed": 0, "unknown": 1}


def test_force_push_protected_branch_passes_when_a_ruleset_blocks_it():
    # The rules are unreadable, but a ruleset still says force pushes are blocked: a real pass.
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        if url.endswith("/protection"):
            response = httpx.Response(404, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("not found", request=response.request, response=response)
        return {"name": "main", "protection": {"enabled": True}}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", lambda base, path, token: [{"type": "non_fast_forward"}])
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "pass"
    assert result["value"] == {"repos_checked": 1, "force_push_allowed": 0, "unknown": 0}


def test_force_push_unreadable_branch_payload_is_unknown_not_allowed():
    # The protection sub-resource 404ed and the branch payload itself cannot be read (a 5xx): the
    # question is open, so the repo counts as unknown rather than as allowing force pushes.
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        response = httpx.Response(404 if url.endswith("/protection") else 500, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("failed", request=response.request, response=response)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", lambda base, path, token: [])
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"repos_checked": 0, "force_push_allowed": 0, "unknown": 1}


def test_force_push_ruleset_lookup_failing_on_a_protected_branch_is_unknown():
    # The branch is protected but its classic protection is unreadable, and the ruleset lookup also
    # fails: nothing can settle whether force pushes are blocked, so the repo is unknown.
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        if url.endswith("/protection"):
            response = httpx.Response(404, request=httpx.Request("GET", url))
            raise httpx.HTTPStatusError("not found", request=response.request, response=response)
        return {"name": "main", "protection": {"enabled": True}}

    def failing_pages(base, path, token):
        response = httpx.Response(500, request=httpx.Request("GET", base + path))
        raise httpx.HTTPStatusError("failed", request=response.request, response=response)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", failing_pages)
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"repos_checked": 0, "force_push_allowed": 0, "unknown": 1}


def test_force_push_rate_limited_branch_excluded_from_denominator():
    # A 403/429 can't be evaluated, so it's excluded from the denominator.
    check = DefaultBranchNoForcePushCheck()
    repos = [{"name": "api", "default_branch": "main"}]

    def fake_get(url, token):
        response = httpx.Response(403, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("forbidden", request=response.request, response=response)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = check.run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"repos_checked": 0, "force_push_allowed": 0, "unknown": 1}


def _raise(status, url, body=None):
    response = httpx.Response(status, json=body or {}, request=httpx.Request("GET", url))
    raise httpx.HTTPStatusError(str(status), request=response.request, response=response)


def test_dependabot_feature_disabled_403_is_not_applicable_not_error():
    def fake_get(url, token):
        _raise(403, url, {"message": "Dependabot alerts are disabled for this repository."})

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = DependabotAlertsCheck().run(owner="acme", token="tok", repos=[{"name": "api"}])
    assert result["status"] == "not_applicable"


def test_code_scanning_disabled_repo_does_not_mask_a_clean_pass():
    def fake_get(url, token):
        if "/api/" in url:
            _raise(403, url, {"message": "Advanced Security must be enabled for this repository to use code scanning."})
        return []

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = CodeScanningCheck().run(owner="acme", token="tok", repos=[{"name": "api"}, {"name": "ui"}])
    assert result["status"] == "pass"


@pytest.mark.parametrize(
    "statuses,unread",
    [((403, 403), False), ((404, 404), None), ((403, 0), False), ((404, 0), True)],
)
def test_code_scanning_counts_only_an_explicit_disabled_403_as_read(statuses, unread):
    # 403 = "feature disabled", 404 = no analysis, 0 = forbidden.
    def fake_get(url, token):
        status = statuses[0] if "/api/" in url else statuses[1]
        if status == 403:
            _raise(403, url, {"message": "Advanced Security must be enabled for this repository to use code scanning."})
        _raise(status or 403, url)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", _paged(fake_get))
        result = CodeScanningCheck().run(owner="acme", token="tok", repos=[{"name": "api"}, {"name": "ui"}])
    assert result.get("unread") is unread


@pytest.mark.parametrize("check", [DependabotAlertsCheck(), CodeScanningCheck()])
def test_alert_checks_keep_other_repos_findings_when_one_page_is_not_json(check):
    def fake_get(url, headers):
        request = httpx.Request("GET", url)
        if "/api/" in url:
            return httpx.Response(200, text="<html>proxy error</html>", request=request)
        return httpx.Response(200, json=[{"security_advisory": {"severity": "critical"}}], request=request)

    with patch("httpx.Client.get", side_effect=fake_get):
        result = check.run(owner="acme", token="tok", repos=[{"name": "api"}, {"name": "ui"}])
    assert result["status"] == "fail"
    assert result["value"]["repos"] == ["ui"]


def _force_push_run(protection, rules):
    """protection: dict, or an int status to raise; rules: list, or an int status to raise."""
    def fake_get(url, token):
        if url.endswith("/protection"):
            if isinstance(protection, int):
                _raise(protection, url)
            return protection
        return {"name": "main"}

    def fake_pages(base, path, token):
        assert path.endswith("/rules/branches/main")
        if isinstance(rules, int):
            _raise(rules, base + path)
        return rules

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", fake_pages)
        return DefaultBranchNoForcePushCheck().run(
            owner="acme", token="tok", repos=[{"name": "api", "default_branch": "main"}]
        )


def test_force_push_ruleset_protected_branch_passes():
    assert _force_push_run(404, [{"type": "pull_request"}, {"type": "non_fast_forward"}])["status"] == "pass"


def test_force_push_ruleset_overrides_a_permissive_classic_rule():
    assert _force_push_run({"allow_force_pushes": {"enabled": True}}, [{"type": "non_fast_forward"}])["status"] == "pass"
    assert _force_push_run({"allow_force_pushes": {"enabled": True}}, [])["status"] == "fail"


def test_force_push_rules_lookup_failure_is_unknown_not_allowed():
    result = _force_push_run(404, 403)
    assert result["status"] == "error"
    assert result["value"]["force_push_allowed"] == 0


def test_branch_protection_partial_unknown_with_all_visible_protected_is_error_not_pass():
    repos = [{"name": f"r{i}", "default_branch": "main"} for i in range(3)]

    def fake_get(url, token):
        if "/r0/" in url:
            return {"protected": True}
        _raise(500, url)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"checked": 3, "protected": 1, "unknown": 2}


def test_branch_protection_visible_unprotected_repo_still_fails_despite_unknowns():
    repos = [{"name": f"r{i}", "default_branch": "main"} for i in range(3)]

    def fake_get(url, token):
        if "/r0/" in url:
            return {"protected": False}
        _raise(403, url)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"]["unknown"] == 2


def test_force_push_partial_unknown_with_all_visible_clear_is_error_and_reports_unknown():
    repos = [{"name": "a", "default_branch": "main"}, {"name": "b", "default_branch": "main"}]

    def fake_get(url, token):
        if "/repos/acme/b/" in url:
            _raise(403, url)
        return {"allow_force_pushes": {"enabled": False}}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        result = DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "error"
    assert result["value"] == {"repos_checked": 1, "force_push_allowed": 0, "unknown": 1}


def test_force_push_visible_violation_still_fails_despite_unknowns():
    repos = [{"name": "a", "default_branch": "main"}, {"name": "b", "default_branch": "main"}]

    def fake_get(url, token):
        if "/repos/acme/b/" in url:
            _raise(403, url)
        return {"allow_force_pushes": {"enabled": True}}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", lambda *a, **k: [])
        result = DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"]["unknown"] == 1


def test_empty_repo_without_a_default_branch_is_skipped_by_branch_checks():
    def fake_get(url, token):
        _raise(404, url)  # neither /protection nor the branch itself exists

    repos = [{"name": "blank", "default_branch": "main"}]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        force = DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=repos)
        protection = BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)
    assert force["value"]["force_push_allowed"] == 0
    assert protection["value"]["protected"] == 0
    # Nothing to protect is not a failure: excluded from the score, not an error.
    assert force["status"] == "not_applicable" and protection["status"] == "not_applicable"


def test_all_empty_repos_are_not_applicable_even_with_several_repos():
    def fake_get(url, token):
        _raise(404, url)

    repos = [{"name": n, "default_branch": None} for n in ("a", "b", "c")]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        assert DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=repos)["status"] == "not_applicable"
        assert BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)["status"] == "not_applicable"


def test_unreachable_repos_keep_the_branch_checks_at_error():
    def fake_get(url, token):
        _raise(403, url)

    repos = [{"name": "a", "default_branch": "main"}, {"name": "b", "default_branch": "main"}]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        force = DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=repos)
        protection = BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)
    assert force["status"] == "error" and protection["status"] == "error"


def test_empty_repo_mixed_with_an_unreachable_one_stays_error():
    def fake_get(url, token):
        _raise(404 if "/empty/" in url else 403, url)

    repos = [{"name": "empty", "default_branch": "main"}, {"name": "locked", "default_branch": "main"}]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        assert BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)["status"] == "error"
        assert DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=repos)["status"] == "error"


def test_shared_client_is_reused_across_gets_and_closed_afterwards():
    from checks import github_checks as gh

    created = []

    class FakeClient:
        def __init__(self, **_):
            created.append(self)
            self.closed = False

        def get(self, url, headers):
            return httpx.Response(200, json={}, request=httpx.Request("GET", url))

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

    with patch("checks.github_checks.httpx.Client", FakeClient):
        with gh.shared_client():
            with gh.shared_client():  # nested scopes share the one pool
                gh._get("https://api.github.com/a", "t")
            assert not created[0].closed
            gh._get("https://api.github.com/b", "t")
        assert len(created) == 1 and created[0].closed
        gh._get("https://api.github.com/c", "t")  # outside a scope: its own throwaway client
        assert len(created) == 2


def test_get_all_pages_reuses_the_scan_client_and_still_works_outside_a_scan():
    from checks import github_checks as gh

    created = []

    class FakeClient:
        def __init__(self, **_):
            created.append(self)
            self.calls = 0

        def get(self, url, headers):
            self.calls += 1
            link = '<https://x/y?page=2>; rel="next"' if self.calls % 2 == 1 else ""
            return httpx.Response(200, json=[self.calls], headers={"Link": link}, request=httpx.Request("GET", url))

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

    with patch("checks.github_checks.httpx.Client", FakeClient):
        with gh.shared_client():
            assert gh._get_all_pages("https://x", "/y", "t") == [1, 2]
            assert gh._get_all_pages("https://x", "/z", "t") == [3, 4]
        assert len(created) == 1  # both paginations (4 requests) went through the one scan client

        assert gh._get_all_pages("https://x", "/y", "t") == [1, 2]  # outside a scan: its own client
        assert len(created) == 2


# --- affected repos on failing results -----------------------------------------------------------


@pytest.mark.parametrize("affected", [0, 2, 25, 26, 60])
def test_branch_protection_names_the_unprotected_repos_and_caps_the_list(
    monkeypatch, affected
):
    names = [f"r{i:03d}" for i in range(affected)]
    repos = [
        {"name": name, "default_branch": "main"} for name in [*reversed(names), "safe"]
    ]

    def fake_get(url, token):
        return {"protected": url.endswith("/safe/branches/main")}

    monkeypatch.setattr("checks.github_checks._get", fake_get)
    result = BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)

    assert result["status"] == ("fail" if affected else "pass")
    assert result["value"].get("repos", []) == names[:25]
    assert result["value"].get("affected_repo_count") == (
        affected if affected >= 25 else None
    )


@pytest.mark.parametrize(
    "check",
    [
        BranchProtectionEnabled,
        SecretScanningEnabled,
        DependabotAlertsCheck,
        CodeScanningCheck,
        DefaultBranchNoForcePushCheck,
    ],
)
def test_affected_repos_at_cap_are_deduplicated_by_id_or_path(monkeypatch, check):
    names = [f"r{i:03d}" for i in range(24)]
    repos = [
        {
            "id": index + 1,
            "name": name,
            "default_branch": "main",
            "security_and_analysis": {"secret_scanning": {"status": "disabled"}},
        }
        for index, name in enumerate(names)
    ]
    # A rename keeps the same ID. An ID-less copy of a known path is also the same repo.
    repos.extend(
        [{**repos[0], "name": "renamed"}, {**repos[1], "id": None, "name": "R001"}]
    )
    partial = {**repos[2], "id": None, "name": "legacy", "full_name": "acme/legacy"}
    repos.extend([partial, {**partial, "full_name": "ACME/LEGACY"}])

    def fake_pages(base_url, path, token):
        if "/rules/" in path:
            return []
        return [
            {"security_advisory": {"severity": "high"}},
            {"security_advisory": {"severity": "high"}},
        ]

    monkeypatch.setattr(
        "checks.github_checks._get",
        lambda url, token: {
            "protected": False,
            "allow_force_pushes": {"enabled": True},
        },
    )
    monkeypatch.setattr("checks.github_checks._get_all_pages", fake_pages)

    result = check().run(owner="acme", token="tok", repos=repos)

    assert result["status"] == "fail"
    assert result["value"]["affected_repo_count"] == 25
    assert result["value"]["repos"] == ["legacy", *names]


def test_passing_results_keep_their_exact_shape_without_a_repos_key():
    repos = [{"name": "api", "default_branch": "main"}]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", lambda url, token: {"protected": True})
        result = BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "pass"
    assert result["value"] == {"checked": 1, "protected": 1, "unknown": 0}


def test_secret_scanning_names_only_repos_known_to_lack_it():
    repos = [
        {"name": "on", "security_and_analysis": {"secret_scanning": {"status": "enabled"}}},
        {"name": "off", "security_and_analysis": {"secret_scanning": {"status": "disabled"}}},
        {"name": "unknown"},
    ]
    result = SecretScanningEnabled().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"] == {"enabled": 1, "total": 2, "unknown": 1, "repos": ["off"]}


def test_dependabot_only_names_repos_with_critical_or_high_alerts():
    repos = [{"name": "bad"}, {"name": "lowonly"}]

    def fake_pages(base, path, token):
        sev = "critical" if "/bad/" in path else "low"
        return [{"security_advisory": {"severity": sev}}]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get_all_pages", fake_pages)
        result = DependabotAlertsCheck().run(owner="acme", token="tok", repos=repos)
    assert result["status"] == "fail"
    assert result["value"]["repos"] == ["bad"]


def test_a_429_with_quota_left_ignores_a_past_reset_and_waits_the_full_cap():
    # Secondary limit: Remaining > 0, no Retry-After. GitHub says wait at least a minute, not ~1s.
    request = httpx.Request("GET", "https://x/y")
    headers = {"X-RateLimit-Remaining": "5", "X-RateLimit-Reset": str(int(time.time() - 30))}
    responses = iter([httpx.Response(429, headers=headers, request=request), httpx.Response(200, json={"ok": 1}, request=request)])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        assert _get("https://x/y", "tok") == {"ok": 1}
    mock_sleep.assert_called_once_with(60)


def test_a_5xx_backs_off_exponentially_even_when_it_carries_a_rate_limit_reset_header():
    # GitHub sends the rate-limit headers on every response; a 502 must not wait until the reset.
    request = httpx.Request("GET", "https://x/y")
    headers = {"X-RateLimit-Reset": str(int(time.time() + 50)), "X-RateLimit-Remaining": "4000"}
    responses = iter([httpx.Response(502, headers=headers, request=request), httpx.Response(200, json={"ok": 1}, request=request)])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        assert _get("https://x/y", "tok") == {"ok": 1}
    mock_sleep.assert_called_once_with(1)  # 2**attempt, not ~50s


def test_branch_names_with_url_special_characters_are_quoted_in_every_check_request():
    # `#`, `?` and `%` in a branch name would otherwise start a fragment/query or a bogus escape.
    repos = [{"name": "demo", "default_branch": "a#b?c%d"}]
    urls = []

    def fake_get(url, token):
        urls.append(url)
        return {"protected": True, "protection": {"allow_force_pushes": {"enabled": False}}}

    def fake_pages(base_url, path, token):
        urls.append(base_url + path)
        return []

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("checks.github_checks._get", fake_get)
        mp.setattr("checks.github_checks._get_all_pages", fake_pages)
        BranchProtectionEnabled().run(owner="acme", token="tok", repos=repos)
        DefaultBranchNoForcePushCheck().run(owner="acme", token="tok", repos=repos)

    assert urls and all("a%23b%3Fc%25d" in u for u in urls)
    assert not any("a#b" in u or "?c" in u for u in urls)


# --- #1688: repo URLs come from full_name ---

def test_repo_api_path_prefers_the_repos_own_full_name():
    from checks.github_checks import _repo_api_path

    assert _repo_api_path("acme", {"name": "api", "full_name": "Acme-Renamed/api"}) == "Acme-Renamed/api"
    assert _repo_api_path("acme", {"name": "api"}) == "acme/api"
    assert _repo_api_path("acme", {"name": "api", "full_name": "not-a-full-name"}) == "acme/api"
    assert _repo_api_path("acme", {"name": "api", "full_name": None}) == "acme/api"


def test_per_repo_checks_address_the_repo_by_full_name():
    from checks.github_checks import BranchProtectionEnabled, CodeScanningCheck, DefaultBranchNoForcePushCheck, DependabotAlertsCheck

    repos = [{"name": "api", "full_name": "moved-owner/api", "default_branch": "main"}]
    urls = []

    def fake_get(url, token):
        urls.append(url)
        if url.endswith("/protection"):
            return {"allow_force_pushes": {"enabled": False}}
        return {"protected": True}

    def fake_pages(base_url, path, token, items_key=None):
        urls.append(path)
        return []

    with patch("checks.github_checks._get", side_effect=fake_get), patch("checks.github_checks._get_all_pages", side_effect=fake_pages):
        for check in (BranchProtectionEnabled(), DependabotAlertsCheck(), CodeScanningCheck(), DefaultBranchNoForcePushCheck()):
            check.run(owner="acme", token="t", repos=repos)

    assert urls and all("moved-owner/api" in u for u in urls)


def test_get_retries_a_headerless_403_whose_body_names_the_secondary_limit():
    # GitHub sometimes sends the secondary limit as a 403 with neither Retry-After nor an exhausted quota.
    request = httpx.Request("GET", "https://x/y")
    body = {"message": "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."}
    responses = iter([httpx.Response(403, json=body, request=request), httpx.Response(200, json={"ok": 1}, request=request)])

    with patch("time.sleep") as mock_sleep, patch("httpx.Client.get", side_effect=lambda url, headers: next(responses)):
        assert _get("https://x/y", "tok") == {"ok": 1}
    mock_sleep.assert_called_once_with(60)


_PLAN_403 = "Upgrade to GitHub Pro or make this repository public to enable this feature."


def _private_free_repo(message):
    """A repo whose protection and rules endpoints answer 403 ``message``; the branch itself exists."""
    def fake_get(url, headers):
        request = httpx.Request("GET", url)
        if "/protection" in url or "/rules/" in url:
            return httpx.Response(403, json={"message": message}, request=request)
        return httpx.Response(200, json={"name": "main", "protected": False}, request=request)

    return patch("httpx.Client.get", side_effect=fake_get)


def test_a_plan_without_branch_protection_means_force_pushes_are_allowed():
    with _private_free_repo(_PLAN_403):
        result = DefaultBranchNoForcePushCheck().run("acme", "tok", repos=[{"name": "priv", "default_branch": "main"}])
    assert result["status"] == "fail"
    assert result["value"]["repos"] == ["priv"] and result["value"]["unknown"] == 0


def test_a_permission_403_on_protection_stays_unknown():
    with _private_free_repo("Resource not accessible by integration"):
        result = DefaultBranchNoForcePushCheck().run("acme", "tok", repos=[{"name": "priv", "default_branch": "main"}])
    assert result["status"] == "error"


def test_an_organization_plan_message_is_recognised_too():
    with _private_free_repo(_PLAN_403.replace("GitHub Pro", "GitHub Team")):
        result = DefaultBranchNoForcePushCheck().run("acme", "tok", repos=[{"name": "priv", "default_branch": "main"}])
    assert result["status"] == "fail"


def test_an_empty_repo_on_a_plan_without_rulesets_has_nothing_to_protect():
    def fake_get(url, headers):
        request = httpx.Request("GET", url)
        if "/rules/" in url:
            return httpx.Response(403, json={"message": _PLAN_403}, request=request)
        return httpx.Response(404, json={"message": "Branch not found"}, request=request)

    with patch("httpx.Client.get", side_effect=fake_get):
        result = DefaultBranchRulesetRequired().run("acme", "tok", repos=[{"name": "priv", "default_branch": "main"}])
    assert result["status"] == "pass"


@pytest.mark.parametrize("check", [DefaultBranchRulesetRequired, DefaultBranchRequiresReview])
def test_a_plan_without_rulesets_counts_as_missing_not_unknown(check):
    repos = [{"name": "priv", "default_branch": "main"}]
    with _private_free_repo(_PLAN_403):
        result = check().run("acme", "tok", repos=repos)
    assert result["status"] == "fail" and result["value"]["unknown"] == 0
    with _private_free_repo("Resource not accessible by integration"):
        assert check().run("acme", "tok", repos=repos)["status"] == "error"
