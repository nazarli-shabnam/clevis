import base64
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from checks import hygiene_checks as h

NOW = datetime(2026, 10, 4, tzinfo=timezone.utc)


def _repo(name="api", **kw):
    return {"name": name, "default_branch": "main", "pushed_at": "2026-10-01T00:00:00Z", "license": {"key": "mit"}, **kw}


def _tree(*paths, truncated=False):
    return {"tree": [{"path": p, "type": "blob"} for p in paths], "truncated": truncated}


def _status_error(code):
    req = httpx.Request("GET", "https://api.github.com/x")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))


def _run(check, repos, get):
    with patch("checks.github_checks._get", side_effect=get):
        return check.run(owner="acme", token="t", repos=repos)


def test_all_hygiene_checks_are_informational_with_unique_ids():
    metas = [c.metadata for c in h.HYGIENE_CHECKS]
    assert all(m.informational for m in metas)
    assert len({m.check_id for m in metas}) == len(metas) == 11


def test_dependabot_alerts_enabled_names_repos_with_the_feature_off():
    repos = [_repo("on"), _repo("off"), _repo("unreadable")]

    def get(url, token):
        if "/off/dependabot/alerts" in url:
            req = httpx.Request("GET", url)
            raise httpx.HTTPStatusError(
                "off",
                request=req,
                response=httpx.Response(
                    403, json={"message": "Dependabot alerts are disabled for this repository."}, request=req
                ),
            )
        if "/unreadable/dependabot/alerts" in url:
            raise _status_error(404)
        return []

    out = _run(h.DependabotAlertsEnabled(), repos, get)

    # One repo has the feature off (named), one could not be read (unknown), one is enabled.
    assert out["status"] == "fail"
    assert out["value"]["checked"] == 2
    assert out["value"]["missing"] == 1
    assert out["value"]["unknown"] == 1
    assert out["value"]["repos"] == ["off"]


def test_dependabot_alerts_enabled_is_all_unknown_when_none_can_be_read():
    def get(url, token):
        raise _status_error(403)  # a missing permission, not the feature being off

    out = _run(h.DependabotAlertsEnabled(), [_repo("a"), _repo("b")], get)

    assert out["status"] == "error"
    assert out["value"]["unknown"] == 2
    assert "repos" not in out["value"]


def test_codeowners_pass_fail_and_empty_repo():
    repos = [_repo("a"), _repo("b"), _repo("empty")]

    def get(url, token):
        if "/a/git/trees" in url:
            return _tree(".github/CODEOWNERS", "README.md")
        if "/b/git/trees" in url:
            return _tree("README.md")
        raise _status_error(409)

    out = _run(h.CodeownersPresent(), repos, get)
    assert out["status"] == "fail"
    assert out["value"] == {"checked": 3, "missing": 1, "unknown": 0, "sampled": 0}


def test_security_policy_pass_and_truncated_tree_is_unknown_not_missing():
    ok = _run(h.SecurityPolicyPresent(), [_repo()], lambda u, t: _tree("SECURITY.md"))
    assert ok["status"] == "pass"
    trunc = _run(h.SecurityPolicyPresent(), [_repo()], lambda u, t: _tree("README.md", truncated=True))
    assert trunc["status"] == "error" and trunc["value"]["unknown"] == 1


def test_license_falls_back_to_the_tree_when_github_detects_none():
    repos = [_repo("a"), _repo("custom", license=None), _repo("bare", license=None)]

    def get(url, token):
        if "/custom/git/trees" in url:
            return _tree("LICENSE")
        if "/bare/git/trees" in url:
            return _tree("README.md")
        raise AssertionError("licensed repo must not hit the API")

    out = _run(h.LicensePresent(), repos, get)
    assert out["status"] == "fail" and out["value"]["missing"] == 1 and out["value"]["checked"] == 3


def test_stale_branches_ignore_default_protected_and_recent_ones():
    branches = [
        {"name": "main", "protected": True, "commit": {"sha": "m"}},
        {"name": "release", "protected": True, "commit": {"sha": "r"}},
        {"name": "old", "protected": False, "commit": {"sha": "o"}},
        {"name": "new", "protected": False, "commit": {"sha": "n"}},
    ]
    dates = {"o": "2026-01-01T00:00:00Z", "n": "2026-09-30T00:00:00Z"}

    def get(url, token):
        if "/branches" in url:
            return branches
        return {"commit": {"committer": {"date": dates[url.rsplit("/", 1)[1]]}}}

    with patch.object(h, "_now", return_value=NOW):
        out = _run(h.StaleBranches(), [_repo()], get)
    assert out["status"] == "fail"
    assert out["value"]["stale_branches"] == 1 and out["value"]["missing"] == 1


def _branch(name, sha=None):
    return {"name": name, "protected": False, "commit": {"sha": sha or name}}


def test_stale_branches_report_sampled_when_more_branches_than_the_lookup_cap():
    branches = [_branch(f"b{i}") for i in range(h._MAX_BRANCH_LOOKUPS + 3)]

    def get(url, token):
        if "/branches" in url:
            return branches
        return {"commit": {"committer": {"date": "2026-09-30T00:00:00Z"}}}

    with patch.object(h, "_now", return_value=NOW):
        out = _run(h.StaleBranches(), [_repo()], get)
    assert out["status"] == "pass" and out["value"]["sampled"] == 1


def test_stale_branches_report_sampled_when_the_first_branch_page_is_full():
    branches = [_branch("main-copy-%d" % i) for i in range(h._BRANCHES_PAGE_SIZE)]
    branches = [{**b, "protected": True} for b in branches]  # nothing to look up, but more may exist

    out = _run(h.StaleBranches(), [_repo()], lambda url, token: branches)
    assert out["value"]["sampled"] == 1


def test_partial_stale_branch_scan_does_not_mark_other_checks_sampled():
    repos = [_repo()]  # the runner hands the same repo dicts to every check
    branches = [_branch(f"b{i}") for i in range(h._MAX_BRANCH_LOOKUPS + 3)]

    def get(url, token):
        if "/branches" in url:
            return branches
        if "/git/trees" in url:
            return _tree("CODEOWNERS")
        return {"commit": {"committer": {"date": "2026-09-30T00:00:00Z"}}}

    with patch.object(h, "_now", return_value=NOW):
        assert _run(h.StaleBranches(), repos, get)["value"]["sampled"] == 1
        assert _run(h.CodeownersPresent(), repos, get)["value"]["sampled"] == 0


def test_stale_branches_not_sampled_when_every_branch_was_inspected():
    def get(url, token):
        if "/branches" in url:
            return [_branch("a")]
        return {"commit": {"committer": {"date": "2026-09-30T00:00:00Z"}}}

    with patch.object(h, "_now", return_value=NOW):
        out = _run(h.StaleBranches(), [_repo()], get)
    assert out["value"]["sampled"] == 0


def test_stale_branches_unparsable_date_skips_that_branch_not_the_check():
    dates = {"bad": "not-a-date", "old": "2026-01-01T00:00:00Z"}

    def get(url, token):
        if "/branches" in url:
            return [_branch("bad"), _branch("old")]
        return {"commit": {"committer": {"date": dates[url.rsplit("/", 1)[1]]}}}

    with patch.object(h, "_now", return_value=NOW):
        out = _run(h.StaleBranches(), [_repo()], get)
    assert out["status"] == "fail" and out["value"]["stale_branches"] == 1


def test_unpinned_third_party_uses_detection():
    text = """
    steps:
      - uses: actions/checkout@v4
      - uses: ./local-action
      - uses: docker://alpine:3
      - uses: acme/own-action@v1
      - uses: thirdparty/tool@v2
      - uses: 'other/tool@0123456789abcdef0123456789abcdef01234567' # pinned
      - uses: bad/tool@main
    """
    assert h.unpinned_third_party_uses(text, "acme") == ["thirdparty/tool@v2", "bad/tool@main"]


def test_unpinned_actions_check_reads_workflow_files():
    wf = base64.b64encode(b"steps:\n  - uses: thirdparty/tool@v2\n").decode()

    def get(url, token):
        if "/git/trees/" in url:
            return _tree(".github/workflows/ci.yml", "README.md")
        return {"content": wf}

    out = _run(h.UnpinnedActions(), [_repo()], get)
    assert out["status"] == "fail" and out["value"]["unpinned_uses"] == 1


def test_unpinned_actions_reports_sampled_when_more_workflows_exist_than_are_read():
    wf = base64.b64encode(b"steps:\n  - uses: actions/checkout@v4\n").decode()
    names = [f".github/workflows/{c}.yml" for c in "abcdefg"]  # 7 files, only the first 5 are read

    def get(url, token):
        if "/git/trees/" in url:
            return _tree(*names)
        return {"content": wf}

    out = _run(h.UnpinnedActions(), [_repo()], get)
    assert out["status"] == "pass" and out["value"]["sampled"] == 1

    few = _run(h.UnpinnedActions(), [_repo()], lambda u, t: _tree(*names[:5]) if "/git/trees/" in u else {"content": wf})
    assert few["value"]["sampled"] == 0


def test_unpinned_actions_quotes_special_characters_in_workflow_filenames():
    wf = base64.b64encode(b"steps:\n  - uses: thirdparty/tool@v2\n").decode()
    requested = []

    def get(url, token):
        if "/git/trees/" in url:
            return _tree(".github/workflows/ci#1 ?%.yml")
        requested.append(url)
        return {"content": wf}

    out = _run(h.UnpinnedActions(), [_repo()], get)
    assert out["status"] == "fail" and out["value"]["unpinned_uses"] == 1
    assert requested[0].endswith("/contents/.github/workflows/ci%231%20%3F%25.yml")


def test_api_errors_make_a_repo_unknown_and_all_unknown_is_error():
    out = _run(h.CodeownersPresent(), [_repo()], lambda u, t: (_ for _ in ()).throw(_status_error(500)))
    assert out["status"] == "error" and out["value"]["unknown"] == 1


def test_compliant_repos_with_some_unreachable_is_error_not_pass():
    repos = [_repo("good")] + [_repo(f"locked{i}") for i in range(14)]

    def get(url, token):
        if "/good/git/trees" in url:
            return _tree(".github/CODEOWNERS")
        raise _status_error(403)

    out = _run(h.CodeownersPresent(), repos, get)
    assert out["status"] == "error"
    assert out["value"]["checked"] == 1 and out["value"]["unknown"] == 14


def test_a_missing_file_still_fails_when_other_repos_are_unreachable():
    repos = [_repo("bare"), _repo("locked")]

    def get(url, token):
        if "/bare/git/trees" in url:
            return _tree("README.md")
        raise _status_error(403)

    out = _run(h.CodeownersPresent(), repos, get)
    assert out["status"] == "fail" and out["value"]["unknown"] == 1


def test_not_applicable_without_active_repos_and_sampling_flag():
    assert _run(h.LicensePresent(), [_repo(archived=True)], lambda u, t: {})["status"] == "not_applicable"
    many = [_repo(f"r{i}") for i in range(h._MAX_REPOS + 5)]
    out = _run(h.LicensePresent(), many, lambda u, t: {})
    assert out["value"]["sampled"] == 1 and out["value"]["checked"] == h._MAX_REPOS


def test_tree_is_fetched_once_per_repo_across_checks():
    repo = _repo()
    calls = []

    def get(url, token):
        calls.append(url)
        return _tree("CODEOWNERS", "SECURITY.md")

    with patch("checks.github_checks._get", side_effect=get):
        h.CodeownersPresent().run("acme", "t", repos=[repo])
        h.SecurityPolicyPresent().run("acme", "t", repos=[repo])
    assert len(calls) == 1


def test_tree_404_is_empty_only_without_a_default_branch():
    gone = lambda u, t: (_ for _ in ()).throw(_status_error(404))  # noqa: E731
    failed = _run(h.CodeownersPresent(), [_repo()], gone)
    assert failed["status"] == "error" and failed["value"]["unknown"] == 1
    # No default branch -> nothing to look up, so it's an empty repo and passes.
    empty = _run(h.CodeownersPresent(), [_repo(default_branch=None)], gone)
    assert empty["status"] == "pass" and empty["value"]["unknown"] == 0


def test_unpinned_actions_truncated_tree_is_unknown_unless_a_violation_was_seen():
    wf = base64.b64encode(b"steps:\n  - uses: thirdparty/tool@v2\n").decode()

    def get(url, token):
        if "/git/trees/" in url:
            return _tree("README.md", truncated=True)
        return {"content": wf}

    out = _run(h.UnpinnedActions(), [_repo()], get)
    assert out["status"] == "error" and out["value"]["unknown"] == 1

    def get_with_wf(url, token):
        if "/git/trees/" in url:
            return _tree(".github/workflows/ci.yml", truncated=True)
        return {"content": wf}

    failing = _run(h.UnpinnedActions(), [_repo()], get_with_wf)
    assert failing["status"] == "fail" and failing["value"]["unpinned_uses"] == 1


def test_the_default_branch_is_quoted_in_the_tree_request():
    urls = []

    def get(url, token):
        urls.append(url)
        return _tree("CODEOWNERS")

    _run(h.HYGIENE_CHECKS[0](), [_repo("a", default_branch="main#2")], get)

    assert urls and "/git/trees/main%232?recursive=1" in urls[0]


def _rules_get(by_repo):
    def get(url, token, *a, **k):
        raise AssertionError(url)

    def pages(base_url, path, token, items_key=None):
        outcome = by_repo[path.split("/")[3]]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return pages


def _run_pages(check, repos, pages):
    with patch("checks.github_checks._get_all_pages", side_effect=pages):
        return check.run(owner="acme", token="t", repos=repos)


def test_ruleset_and_environment_checks_use_repo_full_name():
    repo = _repo("api", full_name="new-owner/renamed", default_branch="release/v1")
    paths = []

    def pages(base_url, path, token, items_key=None):
        paths.append(path)
        return []

    _run_pages(h.DefaultBranchRulesetRequired(), [repo], pages)
    _run_pages(h.ProductionEnvironmentProtected(), [repo], pages)

    assert paths == [
        "/repos/new-owner/renamed/rules/branches/release%2Fv1",
        "/repos/new-owner/renamed/environments",
    ]


def test_ruleset_check_passes_with_a_review_or_status_rule_and_fails_without():
    pages = _rules_get(
        {
            "a": [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}],
            "b": [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "ci"}]}}],
            "c": [{"type": "non_fast_forward"}, {"type": "deletion"}],
            "d": [],
            "e": [{"type": "pull_request", "parameters": {"required_approving_review_count": 0}}],
            "f": [{"type": "required_status_checks", "parameters": {"required_status_checks": []}}],
        }
    )
    res = _run_pages(h.DefaultBranchRulesetRequired(), [_repo(n) for n in "abcdef"], pages)
    assert res["status"] == "fail"
    # c has no review/CI rule, d no rules, e a PR rule with zero approvals, f a status rule naming no check
    assert res["value"]["checked"] == 6 and res["value"]["missing"] == 4
    ok = _run_pages(h.DefaultBranchRulesetRequired(), [_repo("a"), _repo("b")], pages)
    assert ok["status"] == "pass"


def test_ruleset_check_skips_empty_repos_and_reports_unknown_for_api_errors():
    pages = _rules_get({"a": [{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}], "gone": _status_error(404), "boom": _status_error(500)})
    res = _run_pages(h.DefaultBranchRulesetRequired(), [_repo("a"), _repo("gone"), _repo("empty", default_branch=None)], pages)
    assert res["status"] == "pass" and res["value"]["unknown"] == 0
    errored = _run_pages(h.DefaultBranchRulesetRequired(), [_repo("a"), _repo("boom")], pages)
    assert errored["status"] == "error" and errored["value"]["unknown"] == 1


def _env(name, reviewers=True, branches=True):
    return {
        "name": name,
        "protection_rules": [{"type": "required_reviewers", "reviewers": [{}]}] if reviewers else [{"type": "wait_timer"}],
        "deployment_branch_policy": {"protected_branches": True, "custom_branch_policies": False} if branches else None,
    }


def test_production_environment_check():
    pages = _rules_get(
        {
            "ok": [_env("production"), _env("staging", reviewers=False, branches=False)],
            "noreview": [_env("Prod", reviewers=False)],
            "nobranch": [_env("production", branches=False)],
            "none": [],
            "unavailable": _status_error(404),
        }
    )
    check = h.ProductionEnvironmentProtected()
    assert _run_pages(check, [_repo("ok"), _repo("none"), _repo("unavailable")], pages)["status"] == "pass"
    res = _run_pages(check, [_repo("ok"), _repo("noreview"), _repo("nobranch")], pages)
    assert res["status"] == "fail"
    assert res["value"]["missing"] == 2 and res["value"]["unprotected_environments"] == 2


def _run_review(repos, rules=(), protection=None, protection_status=None, branch_exists=True, classic=False):
    """/rules/branches answers `rules`; /branches/<b>/protection answers `protection` or raises `protection_status`;
    `classic` is what /branches/<b> says about classic protection."""
    def get(url, token):
        if not url.endswith("/protection"):
            if not branch_exists:
                raise _status_error(404)
            return {"protected": classic, "protection": {"enabled": classic}}
        if protection_status is not None:
            raise _status_error(protection_status)
        return protection

    with (
        patch("checks.github_checks._get_all_pages", return_value=list(rules)),
        patch("checks.github_checks._get", side_effect=get),
    ):
        return h.DefaultBranchRequiresReview().run(owner="acme", token="t", repos=repos)


def _pr_rule(count):
    return {"type": "pull_request", "parameters": {"required_approving_review_count": count}}


def test_required_review_passes_through_a_ruleset_or_classic_protection():
    assert _run_review([_repo()], rules=[_pr_rule(1)])["status"] == "pass"
    classic = {"required_pull_request_reviews": {"required_approving_review_count": 2}}
    assert _run_review([_repo()], protection=classic)["status"] == "pass"


def test_required_review_fails_when_protected_without_a_review_or_not_protected():
    no_review = {"enforce_admins": {"enabled": True}}  # protected, but no required_pull_request_reviews
    assert _run_review([_repo()], protection=no_review)["status"] == "fail"
    zero = {"required_pull_request_reviews": {"required_approving_review_count": 0}}
    assert _run_review([_repo()], rules=[_pr_rule(0)], protection=zero)["status"] == "fail"
    assert _run_review([_repo()], protection_status=404)["status"] == "fail"  # not protected at all
    # An empty repository keeps a default_branch name but has no branch to protect.
    assert _run_review([_repo()], protection_status=404, branch_exists=False)["status"] == "pass"


def test_required_review_is_unknown_when_protection_cannot_be_read_and_skips_empty_repos():
    out = _run_review([_repo()], protection_status=403)
    assert out["status"] == "error" and out["value"]["unknown"] == 1
    # A token without admin on the repo gets 404, not 403, while the branch itself says it is protected.
    hidden = _run_review([_repo()], protection_status=404, classic=True)
    assert hidden["status"] == "error" and hidden["value"]["unknown"] == 1
    empty = _run_review([_repo(default_branch=None)], protection_status=403)
    assert empty["status"] == "pass"


def _sec(push=None, **kw):
    sec = {"secret_scanning": {"status": "enabled"}}
    if push is not None:
        sec["secret_scanning_push_protection"] = {"status": push}
    return _repo(security_and_analysis=sec, **kw)


def test_push_protection_passes_fails_and_lists_the_repos_without_it():
    check = h.SecretScanningPushProtection()
    ok = check.run("acme", "t", repos=[_sec("enabled", name="a")])
    assert ok["status"] == "pass" and ok["value"] == {"enabled": 1, "total": 1}
    bad = check.run("acme", "t", repos=[_sec("enabled", name="a"), _sec("disabled", name="b"), _sec(name="c")])
    assert bad["status"] == "fail"
    assert bad["value"]["enabled"] == 1 and bad["value"]["total"] == 3 and bad["value"]["repos"] == ["b", "c"]


def test_push_protection_withheld_settings_are_unknown_not_a_pass():
    check = h.SecretScanningPushProtection()
    out = check.run("acme", "t", repos=[_sec("enabled", name="a"), _repo("hidden")])  # no security_and_analysis
    assert out["status"] == "error" and out["value"]["unknown"] == 1
    assert check.run("acme", "t", repos=[_repo("hidden")])["status"] == "error"
    still_fails = check.run("acme", "t", repos=[_sec("disabled", name="b"), _repo("hidden")])
    assert still_fails["status"] == "fail"


def test_push_protection_ignores_archived_repos_and_is_not_applicable_without_repos():
    check = h.SecretScanningPushProtection()
    assert check.run("acme", "t", repos=[_sec("disabled", archived=True)])["status"] == "not_applicable"
    assert check.run("acme", "t", repos=[])["status"] == "not_applicable"


def _wf(default="read", approve=False):
    return {"default_workflow_permissions": default, "can_approve_pull_request_reviews": approve}


def test_workflow_token_check_passes_only_read_only_without_pr_approval():
    check = h.OrgWorkflowTokenPermissions()
    assert _run(check, [], lambda u, t: _wf())["status"] == "pass"
    write = _run(check, [], lambda u, t: _wf("write"))
    assert write["status"] == "fail" and write["value"]["default_workflow_permissions"] == "write"
    assert _run(check, [], lambda u, t: _wf("read", True))["status"] == "fail"


def test_workflow_token_check_is_error_when_unreadable_and_not_applicable_for_a_user():
    check = h.OrgWorkflowTokenPermissions()
    for code in (403, 404):
        out = _run(check, [], lambda u, t, code=code: (_ for _ in ()).throw(_status_error(code)))
        assert out["status"] == "error" and "organization Administration (read)" in out["value"]
    assert _run(check, [], lambda u, t: {})["status"] == "error"  # no default reported
    with patch("checks.github_checks._get", side_effect=AssertionError("no call for a personal account")):
        assert check.run("octocat", "t", account_type="User")["status"] == "not_applicable"


def test_a_malformed_branch_entry_makes_one_repo_unknown_not_the_whole_check_error():
    def get(url, token):
        if "/bad/branches" in url:
            return [{"name": "x", "protected": False, "commit": {}}]  # no commit.sha
        if "/branches" in url:
            return [_branch("a")]
        return {"commit": {"committer": {"date": "2026-09-30T00:00:00Z"}}}

    with patch.object(h, "_now", return_value=NOW):
        out = _run(h.StaleBranches(), [_repo("good"), _repo("bad")], get)
    # Clean-but-partial is `error` (as for any unreachable repo), yet the per-repo counts survive.
    assert out["status"] == "error"
    assert out["value"]["checked"] == 1 and out["value"]["unknown"] == 1


def test_invalid_base64_in_a_workflow_file_makes_one_repo_unknown():
    def get(url, token):
        if "/git/trees" in url:
            return _tree(".github/workflows/ci.yml")
        return {"content": "A"}  # incorrect padding -> binascii.Error (a ValueError)

    out = _run(h.UnpinnedActions(), [_repo()], get)
    assert out["status"] == "error" and out["value"]["unknown"] == 1


def test_a_ruleset_gates_changes_only_when_it_asks_for_a_review_or_a_check():
    """A pull_request rule that requires no approving review reviews nothing, and a status-checks rule that
    names no check gates nothing: `_gates_changes` is what tells those from a rule that really gates."""
    assert h._gates_changes({"type": "pull_request", "parameters": {"required_approving_review_count": 0}}) is False
    assert h._gates_changes({"type": "pull_request", "parameters": {"required_approving_review_count": 1}}) is True
    assert h._gates_changes({"type": "required_status_checks", "parameters": {"required_status_checks": []}}) is False
    assert h._gates_changes(
        {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "ci"}]}}
    ) is True


def test_a_ruleset_rule_that_is_not_a_dict_gates_nothing():
    for rule in (None, "pull_request", 3, ["pull_request"]):
        assert h._gates_changes(rule) is False
