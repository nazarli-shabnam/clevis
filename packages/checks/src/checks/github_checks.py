import threading
import time
from contextlib import contextmanager
from heapq import nsmallest
from urllib.parse import quote

import httpx

from checks.base import Check, CheckMetadata

# Page cap (5,000 items at per_page=100) so a huge org can't OOM the api process. Hitting it raises
# PaginationTruncatedError rather than returning a partial list: a check scored over part of the
# data would report "pass" for resources it never looked at.
_MAX_PAGES = 50


def _q(branch) -> str:
    """A branch name as one URL path segment: `#`, `?` and `%` are legal in git branch names and would
    otherwise start a fragment/query or a bogus escape. An empty repo's null default branch stays "None"."""
    return quote(str(branch), safe="")


def _repo_api_path(owner: str, repo: dict) -> str:
    """``owner/name`` for a repo's REST URLs. The repo's own ``full_name`` is used when it has one: a repo listed
    for ``owner`` can live under a different login (a renamed account, a transfer, different letter case), and
    building the path from ``owner`` and ``name`` then addresses a repo that does not exist."""
    full_name = repo.get("full_name")
    if isinstance(full_name, str):
        parts = full_name.split("/")
        if len(parts) == 2 and all(parts):
            return full_name
    return f"{owner}/{repo['name']}"


class PaginationTruncatedError(RuntimeError):
    """More pages remained after _MAX_PAGES. The affected check reports "error" (counted against the
    score) instead of a false "pass". `results` holds what was fetched, for a caller that can
    tolerate a partial list."""

    def __init__(self, path: str, results: list):
        super().__init__(f"pagination for {path} exceeded {_MAX_PAGES} pages ({len(results)} items fetched)")
        self.path = path
        self.results = results


def _is_secondary_rate_limit(r: httpx.Response) -> bool:
    """GitHub's secondary rate limit returns 403 (not 429), usually with Retry-After. Some responses carry
    neither that nor an exhausted X-RateLimit-Remaining; only the message tells them from a permission refusal."""
    if r.status_code != 403:
        return False
    if "Retry-After" in r.headers or r.headers.get("X-RateLimit-Remaining") == "0":
        return True
    return "secondary rate limit" in r.text.lower()

# Cap on a server-supplied Retry-After so a huge value can't stall a scan.
_MAX_RETRY_AFTER_SECONDS = 60


def _primary_limit_out_of_reach(r: httpx.Response) -> bool:
    """The token's hourly quota is spent and won't reset within one retry cap.

    Retrying (and sleeping) can't succeed before then, so the caller should return the 403/429 at once
    and let the check report the repo as unknown. Secondary limits send Retry-After and are excluded."""
    if r.status_code not in (403, 429) or "Retry-After" in r.headers:
        return False
    if r.headers.get("X-RateLimit-Remaining") != "0":
        return False
    try:
        return float(r.headers["X-RateLimit-Reset"]) - time.time() > _MAX_RETRY_AFTER_SECONDS
    except (KeyError, ValueError):
        return False


def _retry_delay_seconds(r: httpx.Response, attempt: int) -> float:
    """Delay before retrying: Retry-After, then X-RateLimit-Reset, then a fallback.

    Rate-limit responses with neither header wait the full cap (GitHub's documented
    minimum backoff); other statuses (5xx) use exponential backoff."""
    raw = r.headers.get("Retry-After")
    if raw is not None:
        try:
            return min(float(raw), _MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    # GitHub sends the rate-limit headers on every response, so a 5xx carries a reset time too; that must
    # not pace its retry (it would wait up to the cap instead of backing off exponentially).
    # Only an exhausted quota (Remaining absent or 0) means the reset time is when to retry; a limit that fires
    # with quota left is a secondary one, which GitHub says to wait at least a minute for.
    exhausted = r.headers.get("X-RateLimit-Remaining") in (None, "0")
    reset_raw = r.headers.get("X-RateLimit-Reset") if exhausted and (r.status_code == 429 or _is_secondary_rate_limit(r)) else None
    if reset_raw is not None:
        try:
            # A reset already in the past (clock skew, or the window rolled over) means the quota is
            # back: retry almost at once rather than falling through to the full cap.
            return min(max(float(reset_raw) - time.time(), 1.0), _MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    if r.status_code == 429 or _is_secondary_rate_limit(r):
        return _MAX_RETRY_AFTER_SECONDS
    return 2**attempt


def retry_delay(r: httpx.Response, attempt: int) -> float | None:
    """Seconds to wait before retrying `r`, or None when it should not be retried.

    Retried: 429, a rate-limit 403, and 5xx. Not retried: anything else, and a primary quota that is spent
    until well past the retry cap (waiting cannot help). The one retry policy shared by this package's
    requests and the API's GitHubClient, so the two can't drift apart."""
    if _primary_limit_out_of_reach(r):
        return None
    if r.status_code == 429 or _is_secondary_rate_limit(r) or r.status_code >= 500:
        return _retry_delay_seconds(r, attempt)
    return None


def _get_with_retry(client: httpx.Client, url: str, headers: dict) -> httpx.Response:
    # Retry contract shared with the API's GitHubClient (see retry_delay): 3 attempts on connection
    # errors, 429, rate-limit 403, or 5xx.
    for attempt in range(3):
        try:
            r = client.get(url, headers=headers)
        except httpx.RequestError:
            if attempt < 2:
                time.sleep(2**attempt)
                continue
            raise
        delay = retry_delay(r, attempt) if attempt < 2 else None
        if delay is not None:
            time.sleep(delay)
            continue
        return r
    raise RuntimeError("request loop exhausted without returning")


_shared_lock = threading.Lock()
_shared_client: httpx.Client | None = None
_shared_refs = 0


@contextmanager
def shared_client():
    """Reuse one connection pool for every `_get` made inside the block (nestable, thread-safe).

    Without it each `_get` opens and tears down its own client, which costs a TLS handshake per call."""
    global _shared_client, _shared_refs
    with _shared_lock:
        if _shared_refs == 0:
            _shared_client = httpx.Client(timeout=20)
        _shared_refs += 1
        client = _shared_client
    try:
        yield client
    finally:
        with _shared_lock:
            _shared_refs -= 1
            if _shared_refs == 0 and _shared_client is not None:
                _shared_client.close()
                _shared_client = None


def _get(url: str, token: str) -> dict | list:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    # Borrowing through shared_client() (rather than reading the global) pins the client open for the
    # call; outside any outer scope this degrades to one throwaway client per call, as before.
    with shared_client() as client:
        r = _get_with_retry(client, url, headers)
    r.raise_for_status()
    return _json(r)


def _json(r: httpx.Response):
    """``r.json()``, with a non-JSON body raised as an ``httpx.HTTPError`` so the per-repository handlers count
    that repository as unknown instead of losing the whole check."""
    try:
        return r.json()
    except ValueError as exc:
        raise httpx.DecodingError(f"non-JSON response: {exc}") from exc


def _get_all_pages(base_url: str, path: str, token: str, items_key: str | None = None) -> list:
    """Paginate a GitHub list endpoint.

    `items_key` is for endpoints like /installation/repositories that nest the array."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    results = []
    sep = "&" if "?" in path else "?"
    url: str | None = f"{base_url}{path}{sep}per_page=100"
    pages_fetched = 0
    with shared_client() as client:
        while url:
            r = _get_with_retry(client, url, headers)
            r.raise_for_status()
            body = _json(r)
            results.extend(body[items_key] if items_key else body)
            pages_fetched += 1
            url = r.links.get("next", {}).get("url")
            if url and pages_fetched >= _MAX_PAGES:
                raise PaginationTruncatedError(path, results)
    return results


def _feature_disabled(exc: httpx.HTTPStatusError) -> bool:
    """A 403 that means the alert feature is off for the repo (e.g. "Dependabot alerts are
    disabled for this repository", "Advanced Security must be enabled"), as opposed to a
    missing permission -- the former is a real "no alerts", the latter an unknown."""
    if exc.response.status_code != 403:
        return False
    try:
        message = str(exc.response.json().get("message", "")).lower()
    except ValueError:
        return False
    return "disabled" in message or "not enabled" in message or "must be enabled" in message


def _plan_unavailable(exc: httpx.HTTPStatusError) -> bool:
    """A 403 saying the plan has no branch protection or rulesets for this repo (private, GitHub Free): nothing
    protects the branch, unlike a missing-permission 403, where Clevis cannot tell."""
    if exc.response.status_code != 403:
        return False
    try:
        message = str(exc.response.json().get("message", ""))
    except (ValueError, AttributeError):
        return False
    # A user's repo names GitHub Pro, an organization's GitHub Team.
    return message.startswith(("Upgrade to GitHub Pro", "Upgrade to GitHub Team"))


def _branch_rules(base_url: str, repo_path: str, branch: str, token: str) -> list | None:
    """The active ruleset rules on ``branch``, every page; None where the plan has no rulesets (that answer does not
    say the branch exists). Other errors raise."""
    try:
        return _get_all_pages(base_url, f"/repos/{repo_path}/rules/branches/{_q(branch)}", token)
    except httpx.HTTPStatusError as exc:
        if _plan_unavailable(exc):
            return None
        raise


def _has_non_fast_forward_rule(base_url: str, owner: str, repo: str, branch: str, token: str) -> bool:
    """True when an active ruleset blocks force pushes on ``branch`` (rulesets don't show up
    in the classic /protection endpoint). Every page is read. A failed lookup raises -- the
    caller must treat it as unknown, not as "no rule"."""
    rules = _branch_rules(base_url, f"{owner}/{repo}", branch, token)
    return any(isinstance(r, dict) and r.get("type") == "non_fast_forward" for r in rules or [])


def _classic_protection_enabled(base_url: str, owner: str, repo: str, branch: str, token: str) -> bool | None:
    """Whether the branch is protected, from the branch payload; None when it does not exist (empty repository).

    `/protection` answers 404 both when classic protection is off and when this token may not read it
    (GitHub does not show it to non-admins), so only this field tells the two apart.
    """
    try:
        details = _get(f"{base_url}/repos/{owner}/{repo}/branches/{_q(branch)}", token)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise
    return bool((details.get("protection") or {}).get("enabled"))


class OrgMFARequired(Check):
    metadata = CheckMetadata(
        check_id="organization_members_mfa_required",
        title="Organization requires 2FA/MFA",
        severity="high",
        remediation="Require two-factor authentication for all org members in org settings.",
    )
    requires_repos = False  # org-level: reads /orgs/{owner}, never the repo list

    def run(
        self,
        owner: str,
        token: str,
        base_url: str = "https://api.github.com",
        repos: list | None = None,  # unused — MFA check operates at org level
        account_type: str = "Organization",
    ) -> dict:
        if account_type == "User":
            # No MFA-requirement setting exists for personal accounts, and an installation
            # token can't read /user's 2FA status, so exclude from scoring.
            return {
                "status": "not_applicable",
                "value": "MFA requirement doesn't apply to personal accounts",
            }
        org = _get(f"{base_url}/orgs/{owner}", token)
        if "two_factor_requirement_enabled" not in org:
            return {
                "status": "error",
                "value": "Token lacks org-owner scope to read MFA requirement status",
            }
        enabled = bool(org["two_factor_requirement_enabled"])
        return {"status": "pass" if enabled else "fail", "value": enabled}


# A failing check names the repos behind it so a later scan can show what changed. Capped because the
# value is stored with every scan (a 2,000-repo org with nothing protected must not store 2,000 names).
MAX_AFFECTED_REPOS = 25


def _with_repos(value: dict, owner: str, repos: list[dict]) -> dict:
    """Keep the capped list and count repository identities before dropping names."""
    if not repos:
        return value
    if len(repos) < MAX_AFFECTED_REPOS:
        # Preserve the names used by existing repo-scoped waivers below the cap.
        value["repos"] = sorted(repo["name"] for repo in repos)
        return value

    seen: set[int | str] = set()
    # A partial record can omit the ID. If a full record names the same path, prefer it.
    paths_without_id = {
        _repo_api_path(owner, repo).casefold()
        for repo in repos
        if type(repo.get("id")) is not int
    }
    identified_paths = (
        paths_without_id.intersection(
            _repo_api_path(owner, repo).casefold()
            for repo in repos
            if type(repo.get("id")) is int
        )
        if paths_without_id
        else ()
    )

    def unique_names():
        for repo in repos:
            repo_id = repo.get("id")
            identity = (
                repo_id
                if type(repo_id) is int
                else _repo_api_path(owner, repo).casefold()
            )
            if identity not in seen and identity not in identified_paths:
                seen.add(identity)
                yield repo["name"]

    value["repos"] = nsmallest(MAX_AFFECTED_REPOS, unique_names())
    value["affected_repo_count"] = len(seen)
    return value


class BranchProtectionEnabled(Check):
    metadata = CheckMetadata(
        check_id="repository_default_branch_protection_enabled",
        title="Default branch has protection rules",
        severity="high",
        remediation="Enable branch protection for default branch on all active repositories.",
    )

    reads_each_repo = True

    def run(
        self,
        owner: str,
        token: str,
        base_url: str = "https://api.github.com",
        repos: list | None = None,
        account_type: str = "Organization",  # unused — these checks are already per-repo
    ) -> dict:
        if repos is None:
            repos = _get_all_pages(base_url, f"/orgs/{owner}/repos", token)
        if len(repos) == 0:
            return {"status": "not_applicable", "value": {"checked": 0, "protected": 0, "unknown": 0}}
        checked = 0
        protected = 0
        unknown = 0
        unprotected: list[dict] = []
        for repo in repos:
            checked += 1
            branch = repo.get("default_branch")
            try:
                details = _get(f"{base_url}/repos/{_repo_api_path(owner, repo)}/branches/{_q(branch)}", token)
                if details.get("protected"):
                    protected += 1
                else:
                    unprotected.append(repo)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    # The branch itself doesn't exist (an empty repository): nothing to protect,
                    # so it isn't counted. (An unprotected branch is a 200 with protected=false.)
                    checked -= 1
                else:
                    # 403/429/5xx: can't be evaluated; not a failure.
                    unknown += 1
            except httpx.HTTPError:
                unknown += 1
        evaluable = checked - unknown
        if evaluable == 0:
            value = {"checked": checked, "protected": protected, "unknown": unknown}
            # Every repo was empty (nothing to protect): not applicable. Unreachable repos stay an error.
            # "unread": None = no evidence either way (a 404 is an empty repository or one the token can't see).
            if unknown == 0:
                return {"status": "not_applicable", "value": value, "unread": None}
            return {"status": "error", "value": value, "unread": True}
        compliant = protected == evaluable
        value = _with_repos({"checked": checked, "protected": protected, "unknown": unknown}, owner, unprotected)
        if compliant and unknown > 0:
            # Same as DependabotAlertsCheck: a clean result from only the reachable repos is not a pass.
            return {"status": "error", "value": value}
        return {"status": "pass" if compliant else "fail", "value": value}


class SecretScanningEnabled(Check):
    metadata = CheckMetadata(
        check_id="repository_secret_scanning_enabled",
        title="Secret scanning enabled",
        severity="medium",
        remediation="Enable secret scanning for repositories where available.",
    )

    def run(
        self,
        owner: str,
        token: str,
        base_url: str = "https://api.github.com",
        repos: list | None = None,
        account_type: str = "Organization",  # unused — these checks are already per-repo
    ) -> dict:
        if repos is None:
            repos = _get_all_pages(base_url, f"/orgs/{owner}/repos", token)
        if len(repos) == 0:
            return {"status": "not_applicable", "value": {"enabled": 0, "total": 0}}
        enabled = 0
        total = 0
        unknown = 0
        disabled_repos: list[dict] = []
        for repo in repos:
            sec = repo.get("security_and_analysis")
            if not sec:
                # GitHub only returns security_and_analysis to callers with admin access to the repo;
                # otherwise the key is absent, which says nothing about whether scanning is on.
                unknown += 1
                continue
            total += 1
            if (sec.get("secret_scanning") or {}).get("status") == "enabled":
                enabled += 1
            else:
                disabled_repos.append(repo)
        value = {"enabled": enabled, "total": total}
        if unknown:
            value["unknown"] = unknown
        value = _with_repos(value, owner, disabled_repos)
        compliant = enabled == total
        if total == 0 or (compliant and unknown > 0):
            # Same as the other per-repo checks: a clean result from only the repos we could read
            # (or from none of them) is not a pass.
            return {"status": "error", "value": value}
        return {"status": "pass" if compliant else "fail", "value": value}


class DependabotAlertsCheck(Check):
    metadata = CheckMetadata(
        check_id="repository_dependabot_alerts_clear",
        title="No open critical/high Dependabot alerts",
        severity="high",
        remediation="Resolve or dismiss open Dependabot alerts, prioritizing critical and high severity.",
    )

    reads_each_repo = True

    def run(
        self,
        owner: str,
        token: str,
        base_url: str = "https://api.github.com",
        repos: list | None = None,
        account_type: str = "Organization",  # unused — these checks are already per-repo
    ) -> dict:
        if repos is None:
            repos = _get_all_pages(base_url, f"/orgs/{owner}/repos", token)
        if len(repos) == 0:
            return {"status": "not_applicable", "value": {"critical": 0, "high": 0, "medium": 0, "low": 0}}
        counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        forbidden = 0
        disabled = 0
        affected: list[dict] = []
        for repo in repos:
            try:
                # Paginated: GitHub returns 30 alerts per page by default, and counts past page 1
                # would otherwise be dropped (a repo with 30+ low alerts hides its criticals).
                alerts = _get_all_pages(
                    base_url, f"/repos/{_repo_api_path(owner, repo)}/dependabot/alerts?state=open", token
                )
            except httpx.HTTPStatusError as exc:
                # GitHub answers a repo with Dependabot alerts turned off with a 403 saying so
                # (_feature_disabled). A 404 means the repo itself can't be seen with this token, so,
                # like a missing-scope 403, the count is unknown, not zero.
                if _feature_disabled(exc):
                    disabled += 1
                    continue
                # 403, 404 and any other status (451, 429/5xx after retries): unknown, not zero, and
                # one odd repo must not hide every other repo's findings.
                forbidden += 1
                continue
            except PaginationTruncatedError:
                # More open alerts than the pagination cap: this repo's count is unknown.
                forbidden += 1
                continue
            except httpx.HTTPError:
                forbidden += 1
                continue
            urgent = False
            for alert in alerts:
                severity = (alert.get("security_advisory") or {}).get("severity")
                if severity in counts:
                    counts[severity] += 1
                    urgent = urgent or severity in ("critical", "high")
            if urgent:
                affected.append(repo)
        if disabled == len(repos):
            return {"status": "not_applicable", "value": counts}
        if forbidden and forbidden + disabled == len(repos):
            return {"status": "error", "value": counts, "unread": forbidden == len(repos)}
        compliant = counts["critical"] == 0 and counts["high"] == 0
        if compliant and forbidden > 0:
            # A clean result from only the reachable repos must not be reported as "pass";
            # a "fail" from visible repos stays valid.
            return {"status": "error", "value": counts}
        return {"status": "pass" if compliant else "fail", "value": _with_repos(counts, owner, affected)}


class CodeScanningCheck(Check):
    metadata = CheckMetadata(
        check_id="repository_code_scanning_alerts_clear",
        title="No open code scanning alerts",
        severity="medium",
        remediation="Resolve open code scanning alerts surfaced by CodeQL or a connected SAST tool.",
    )

    reads_each_repo = True

    def run(
        self,
        owner: str,
        token: str,
        base_url: str = "https://api.github.com",
        repos: list | None = None,
        account_type: str = "Organization",  # unused — these checks are already per-repo
    ) -> dict:
        if repos is None:
            repos = _get_all_pages(base_url, f"/orgs/{owner}/repos", token)
        total_repos = len(repos)
        if total_repos == 0:
            return {"status": "not_applicable", "value": {"open": 0, "repos_with_alerts": 0, "total_repos": 0}}
        open_count = 0
        repos_with_alerts = 0
        forbidden = 0
        disabled = 0
        missing = 0  # the part of `disabled` that was a 404, which says nothing about whether the repo was read
        with_alerts: list[dict] = []
        for repo in repos:
            try:
                alerts = _get_all_pages(
                    base_url, f"/repos/{_repo_api_path(owner, repo)}/code-scanning/alerts?state=open", token
                )
            except httpx.HTTPStatusError as exc:
                # 404 = no code scanning analysis has ever run on the repo. That is code scanning
                # not set up, not "no alerts": count it as disabled, so an org where nothing is
                # scanned is not_applicable instead of a pass. 403 = no access, so the count is
                # unknown, not zero.
                if exc.response.status_code == 404 or _feature_disabled(exc):
                    disabled += 1
                    missing += exc.response.status_code == 404
                    continue
                # 403 and any other status (451, 429/5xx after retries): unknown, not zero, and
                # one odd repo must not hide every other repo's findings.
                forbidden += 1
                continue
            except PaginationTruncatedError:
                # More open alerts than the pagination cap: this repo's count is unknown.
                forbidden += 1
                continue
            except httpx.HTTPError:
                forbidden += 1
                continue
            if alerts:
                repos_with_alerts += 1
                open_count += len(alerts)
                with_alerts.append(repo)
        value = _with_repos(
            {"open": open_count, "repos_with_alerts": repos_with_alerts, "total_repos": total_repos}, owner, with_alerts
        )
        if disabled == total_repos:
            # A "feature disabled" 403 is an answer; 404s alone are no evidence either way.
            return {"status": "not_applicable", "value": value, "unread": False if disabled > missing else None}
        if forbidden and forbidden + disabled == total_repos:
            return {"status": "error", "value": value, "unread": disabled == missing}
        compliant = open_count == 0
        if compliant and forbidden > 0:
            # Same as DependabotAlertsCheck: don't report "pass" while some repos are unknown.
            return {"status": "error", "value": value}
        return {"status": "pass" if compliant else "fail", "value": value}


class DefaultBranchNoForcePushCheck(Check):
    metadata = CheckMetadata(
        check_id="repository_default_branch_no_force_push",
        title="Default branch disallows force pushes",
        severity="high",
        remediation="Disable 'Allow force pushes' in the default branch's protection rules.",
    )

    reads_each_repo = True

    def run(
        self,
        owner: str,
        token: str,
        base_url: str = "https://api.github.com",
        repos: list | None = None,
        account_type: str = "Organization",  # unused — these checks are already per-repo
    ) -> dict:
        if repos is None:
            repos = _get_all_pages(base_url, f"/orgs/{owner}/repos", token)
        if len(repos) == 0:
            return {"status": "not_applicable", "value": {"repos_checked": 0, "force_push_allowed": 0, "unknown": 0}}
        checked = 0
        force_push_allowed = 0
        unknown = 0
        allowing: list[dict] = []
        for repo in repos:
            branch = repo.get("default_branch")
            repo_owner, repo_name = _repo_api_path(owner, repo).split("/", 1)
            try:
                # The plain /branches/{branch} response never includes
                # `allow_force_pushes`; only the protection sub-resource does.
                details = _get(f"{base_url}/repos/{repo_owner}/{repo_name}/branches/{_q(branch)}/protection", token)
                classic_allows = bool((details.get("allow_force_pushes") or {}).get("enabled"))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404 and not _plan_unavailable(exc):
                    # 403/429: can't evaluate, so exclude from the denominator.
                    unknown += 1
                    continue
                # A 404 here is one of three things: the branch is gone (empty repository), classic
                # protection is off, or this token may not read it. Only the branch payload tells the
                # last two apart; a non-admin token gets a 404 even on a protected branch.
                try:
                    protected = _classic_protection_enabled(base_url, repo_owner, repo_name, branch, token)
                except httpx.HTTPError:
                    unknown += 1
                    continue
                if protected is None:
                    continue  # empty repo: no default branch to protect
                if protected:
                    # The branch is protected but its rules are not readable with this token, so whether
                    # force pushes are allowed is unknown -- unless a ruleset blocks them explicitly.
                    try:
                        if not _has_non_fast_forward_rule(base_url, repo_owner, repo_name, branch, token):
                            unknown += 1
                            continue
                    except httpx.HTTPError:
                        unknown += 1
                        continue
                    checked += 1
                    continue
                classic_allows = True
            except httpx.HTTPError:
                unknown += 1
                continue
            if classic_allows:
                # An active ruleset can still block force pushes, whatever classic protection says.
                try:
                    ruleset_blocks = _has_non_fast_forward_rule(base_url, repo_owner, repo_name, branch, token)
                except httpx.HTTPError:
                    unknown += 1
                    continue
                if not ruleset_blocks:
                    force_push_allowed += 1
                    allowing.append(repo)
            checked += 1
        value = {"repos_checked": checked, "force_push_allowed": force_push_allowed, "unknown": unknown}
        if checked == 0:
            # No repo evaluated: all empty (nothing to protect) is not applicable, unreachable is an error.
            if unknown == 0:
                return {"status": "not_applicable", "value": value, "unread": None}
            return {"status": "error", "value": value, "unread": True}
        compliant = force_push_allowed == 0
        if compliant and unknown > 0:
            # Same as DependabotAlertsCheck: a clean result from only the reachable repos is not a pass.
            return {"status": "error", "value": _with_repos(value, owner, allowing)}
        return {"status": "pass" if compliant else "fail", "value": _with_repos(value, owner, allowing)}
