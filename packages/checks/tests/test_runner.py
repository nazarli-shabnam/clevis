"""Tests for checks.runner: org repos are fetched only once."""
from unittest.mock import MagicMock, patch

import httpx

from checks.github_checks import PaginationTruncatedError
from checks.runner import run_all_checks


FAKE_REPOS = [
    {"name": "api", "default_branch": "main", "security_and_analysis": {}},
    {"name": "ui", "default_branch": "main", "security_and_analysis": {}},
]

FAKE_ORG = {"two_factor_requirement_enabled": True}

FAKE_BRANCH = {"protected": True}


def test_run_all_checks_fetches_repos_once():
    """_get_all_pages must be called exactly once, not once per check."""
    with (
        patch("checks.runner._get_all_pages", return_value=FAKE_REPOS) as mock_pages,
        patch("checks.github_checks._get") as mock_get,
        patch("checks.github_checks._get_all_pages", return_value=[]),  # ruleset / environment lookups
    ):
        # _get is called for: org detail (MFA), N branch details (BranchProtection +
        # DefaultBranchNoForcePushCheck), and N dependabot/code-scanning alert lists.
        def fake_get(url, token):
            if "/orgs/" in url and "/repos" not in url:
                return FAKE_ORG
            if "/branches/" in url:
                return FAKE_BRANCH
            return []  # dependabot/code-scanning alert lists

        mock_get.side_effect = fake_get

        result = run_all_checks(owner="acme", token="tok")

    mock_pages.assert_called_once_with(
        "https://api.github.com", "/orgs/acme/repos", "tok"
    )

    assert len(result["checks"]) == 16
    check_ids = {c["id"] for c in result["checks"]}
    assert "organization_members_mfa_required" in check_ids
    assert "repository_default_branch_protection_enabled" in check_ids
    assert "repository_secret_scanning_enabled" in check_ids
    assert "repository_dependabot_alerts_clear" in check_ids
    assert "repository_code_scanning_alerts_clear" in check_ids
    assert "repository_default_branch_no_force_push" in check_ids

    assert result["repo_count"] == len(FAKE_REPOS)


def test_run_all_checks_passes_repos_to_checks():
    """Repos fetched by runner are forwarded — checks must not re-fetch."""
    sentinel = [{"name": "sentinel", "default_branch": "main", "security_and_analysis": {}}]

    with (
        patch("checks.runner._get_all_pages", return_value=sentinel),
        patch("checks.github_checks._get_all_pages", return_value=[]) as mock_check_pages,
        patch("checks.github_checks._get") as mock_get,
    ):
        mock_get.return_value = FAKE_ORG

        run_all_checks(owner="acme", token="tok")

    # The repo list must not be re-fetched inside the checks (repos passed in). The alert checks do
    # page through each repo's own alerts, so only the org repo-list path is forbidden.
    assert [c.args[1] for c in mock_check_pages.call_args_list if c.args[1] == "/orgs/acme/repos"] == []


def test_run_all_checks_personal_account_uses_installation_repos():
    """A personal (User-type) account's repos must come from /installation/repositories,
    not /orgs/{owner}/repos (which 404s for a User account)."""
    with (
        patch("checks.runner._get_all_pages", return_value=FAKE_REPOS) as mock_pages,
        patch("checks.github_checks._get") as mock_get,
    ):
        mock_get.side_effect = lambda url, token: FAKE_BRANCH if "/branches/" in url else []
        result = run_all_checks(owner="octocat", token="tok", account_type="User")

    mock_pages.assert_called_once_with(
        "https://api.github.com", "/installation/repositories", "tok", items_key="repositories"
    )
    mfa = next(c for c in result["checks"] if c["id"] == "organization_members_mfa_required")
    assert mfa["status"] == "not_applicable"
    # MFA's /orgs/{owner} call is skipped for a personal account.
    assert all("/orgs/" not in call.args[0] for call in mock_get.call_args_list)


def test_run_all_checks_personal_account_falls_back_to_user_repos_on_auth_mismatch():
    """A legacy PAT (not an installation token) 401s/403s on /installation/repositories --
    fall back to /user/repos."""
    forbidden = httpx.HTTPStatusError(
        "boom", request=MagicMock(), response=MagicMock(status_code=403),
    )

    def fake_pages(base_url, path, token, items_key=None):
        if path == "/installation/repositories":
            raise forbidden
        # GitHub rejects `type` together with `affiliation` (422), so the fallback must not send it.
        assert path == "/user/repos?affiliation=owner"
        assert "type=" not in path
        return FAKE_REPOS

    with (
        patch("checks.runner._get_all_pages", side_effect=fake_pages),
        patch("checks.github_checks._get", return_value=[]),
    ):
        result = run_all_checks(owner="octocat", token="tok", account_type="User")

    assert result["repo_count"] == len(FAKE_REPOS)


def test_archived_repos_are_excluded():
    repos = FAKE_REPOS + [
        {"name": "old", "default_branch": "main", "archived": True, "security_and_analysis": {}},
    ]
    with (
        patch("checks.runner._get_all_pages", return_value=repos),
        patch("checks.github_checks._get", side_effect=lambda url, token: FAKE_ORG if "/repos/" not in url else (FAKE_BRANCH if "/branches/" in url else [])),
    ):
        result = run_all_checks(owner="acme", token="tok")
    assert result["repo_count"] == 2


def test_a_truncated_ruleset_listing_errors_that_check_instead_of_passing_it():
    """A repo whose rules overflow the page cap must come out as "error", never a false "pass"."""
    def pages(base_url, path, token, items_key=None):
        if "/rules/branches/" in path:
            raise PaginationTruncatedError(path, [])
        return []

    def fake_get(url, token):
        if "/protection" in url:
            return {"allow_force_pushes": {"enabled": True}}  # classic protection allows force pushes
        if "/branches/" in url:
            return FAKE_BRANCH
        return FAKE_ORG if "/repos/" not in url else []

    with (
        patch("checks.runner._get_all_pages", return_value=FAKE_REPOS),
        patch("checks.github_checks._get_all_pages", side_effect=pages),
        patch("checks.github_checks._get", side_effect=fake_get),
    ):
        result = run_all_checks(owner="acme", token="tok")

    force_push = next(c for c in result["checks"] if c["id"] == "repository_default_branch_no_force_push")
    assert force_push["status"] == "error"
    assert force_push["value"] == {"repos_checked": 0, "force_push_allowed": 0, "unknown": 2}
    # An unrelated check in the same run is not dragged down with it.
    mfa = next(c for c in result["checks"] if c["id"] == "organization_members_mfa_required")
    assert mfa["status"] == "pass"


def test_run_all_checks_skips_hygiene_checks_when_excluded():
    from checks.hygiene_checks import HYGIENE_CHECKS

    hygiene_ids = {cls.metadata.check_id for cls in HYGIENE_CHECKS}
    with patch("checks.runner._fetch_repos", return_value=[]), patch("checks.github_checks._get_all_pages", return_value=[]), patch(
        "checks.github_checks._get", return_value={}
    ):
        with_hygiene = run_all_checks(owner="acme", token="tok")
        without = run_all_checks(owner="acme", token="tok", include_hygiene=False)

    assert hygiene_ids <= {c["id"] for c in with_hygiene["checks"]}
    assert not hygiene_ids & {c["id"] for c in without["checks"]}
    assert len(without["checks"]) == 6


def test_an_org_scanned_with_an_installation_token_lists_only_the_installations_repos():
    """#1688: /orgs/{org}/repos also returns public repos outside a selected-repos installation, whose alert lists
    answer 403 and keep the alert checks from ever passing."""
    with (
        patch("checks.runner._get_all_pages", return_value=FAKE_REPOS) as mock_pages,
        # The alert checks list per repo through github_checks' own pager: keep them off the network.
        patch("checks.github_checks._get_all_pages", return_value=[]),
        patch("checks.github_checks._get", side_effect=lambda url, token: FAKE_ORG if url.endswith("/orgs/acme") else FAKE_BRANCH),
    ):
        run_all_checks(owner="acme", token="ghs_installation", include_hygiene=False)

    mock_pages.assert_called_once_with(
        "https://api.github.com", "/installation/repositories", "ghs_installation", items_key="repositories"
    )


def test_an_installation_token_for_another_account_does_not_get_that_accounts_repos_scanned_as_the_owner():
    from checks.runner import _fetch_repos

    foreign = [{"name": "secret", "owner": {"login": "beta"}}, {"name": "tools", "owner": {"login": "Beta"}}]
    mine = [{"name": "api", "owner": {"login": "ACME"}}, {"name": "ui"}]  # case-insensitive; no owner info is kept
    with patch("checks.runner._get_all_pages", return_value=[*foreign, *mine]):
        repos = _fetch_repos("https://api.github.com", "acme", "ghs_installation", "Organization")
    assert [r["name"] for r in repos] == ["api", "ui"]


def test_excluded_repos_are_dropped_before_any_check_and_named_in_the_result():
    repos = FAKE_REPOS + [
        {"name": "Sandbox-1", "default_branch": "main", "security_and_analysis": {}},
        {"name": "legacy", "default_branch": "main", "security_and_analysis": {}},
        {"name": "old", "default_branch": "main", "archived": True, "security_and_analysis": {}},
    ]
    seen = []

    def fake_get(url, token):
        seen.append(url)
        return FAKE_ORG if "/repos/" not in url else (FAKE_BRANCH if "/branches/" in url else [])

    with (
        patch("checks.runner._get_all_pages", return_value=repos),
        patch("checks.github_checks._get", side_effect=fake_get),
    ):
        result = run_all_checks(owner="acme", token="tok", exclude_repos=["sandbox-*", "LEGACY"])

    assert result["repo_count"] == 2
    assert result["excluded_repos"] == ["Sandbox-1", "legacy"]  # archived ones are not "excluded": they never counted
    assert not any("/sandbox" in u.lower() or "/legacy" in u for u in seen)


def test_is_excluded_matches_names_and_globs_case_insensitively():
    from checks.runner import is_excluded

    assert is_excluded("Sandbox-9", ["sandbox-*"]) and is_excluded("api", ["API"]) and is_excluded("a1", ["a?"])
    assert not is_excluded("api-gateway", ["api"]) and not is_excluded("api", [])


def test_an_excluded_repos_outside_collaborators_do_not_reach_the_identity_check():
    from checks.runner import _run_checks

    seen = {}

    def fake_identity(stored):
        seen.update(stored)
        return []

    stored = {
        "members": [],
        "collaborators": [
            {"repo": "acme/Sandbox-1", "login": "x", "permission": "admin", "is_outside_collaborator": True},
            {"repo": "acme/api", "login": "y", "permission": "admin", "is_outside_collaborator": True},
        ],
    }
    with (
        patch("checks.runner._get_all_pages", return_value=FAKE_REPOS),
        patch("checks.github_checks._get", return_value=FAKE_ORG),
        patch("checks.runner.identity_checks", side_effect=fake_identity),
    ):
        _run_checks("acme", "tok", "https://api.github.com", "Organization", False, stored, ["sandbox-*"])

    assert [c["login"] for c in seen["collaborators"]] == ["y"]


def test_run_all_checks_reports_progress_once_the_repos_are_listed_and_after_every_check():
    seen = []
    with (
        patch("checks.runner._get_all_pages", return_value=FAKE_REPOS),
        patch("checks.github_checks._get", return_value=FAKE_ORG),
        patch("checks.github_checks._get_all_pages", return_value=[]),
    ):
        result = run_all_checks(
            owner="acme", token="t", include_hygiene=False, on_progress=lambda d, t, label: seen.append((d, t, label))
        )

    total = len(result["checks"])
    assert [s[:2] for s in seen] == [(i, total) for i in range(total + 1)]
    assert seen[0][2] == "Repositories listed"
    assert [s[2] for s in seen[1:]] == [c["title"] for c in result["checks"]]


def test_a_progress_callback_that_raises_never_fails_the_scan():
    def boom(*_):
        raise RuntimeError("progress sink is down")

    with (
        patch("checks.runner._get_all_pages", return_value=FAKE_REPOS),
        patch("checks.github_checks._get", return_value=FAKE_ORG),
        patch("checks.github_checks._get_all_pages", return_value=[]),
    ):
        result = run_all_checks(owner="acme", token="t", include_hygiene=False, on_progress=boom)

    assert result["checks"]
