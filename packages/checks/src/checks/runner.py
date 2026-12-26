import fnmatch
from collections.abc import Callable
from dataclasses import asdict
import logging

import httpx

from checks.github_checks import (
    BranchProtectionEnabled,
    CodeScanningCheck,
    DefaultBranchNoForcePushCheck,
    DependabotAlertsCheck,
    OrgMFARequired,
    SecretScanningEnabled,
    _get_all_pages,
    shared_client,
)
from checks.hygiene_checks import HYGIENE_CHECKS
from checks.identity_checks import identity_checks

logger = logging.getLogger(__name__)


def _owned_by(repos: list, owner: str) -> list:
    """The repos of an installation token that belong to `owner`. A token for another account's installation (a
    client-supplied `ghs_` token) would otherwise get its own repos scanned and reported under `owner`. A repo
    with no owner information is kept (nothing says it is foreign)."""
    wanted = owner.lower()
    kept = []
    for repo in repos:
        login = (repo.get("owner") or {}).get("login") if isinstance(repo, dict) else None
        if not isinstance(login, str) or login.lower() == wanted:
            kept.append(repo)
    return kept


def _fetch_repos(base_url: str, owner: str, token: str, account_type: str) -> list:
    """Repo list for either a GitHub org or a personal (User-type) account.

    For an org, an App installation token (``ghs_``) lists /installation/repositories: an installation limited to
    selected repositories can only read those, while /orgs/{org}/repos also returns the org's other public repos,
    whose alert lists then answer 403 and keep the alert checks from ever passing. Any other token (a PAT) still
    lists /orgs/{org}/repos.

    A User token may be an App installation token or a PAT, so try
    /installation/repositories first and fall back to /user/repos on 401/403."""
    if account_type != "User":
        if token.startswith("ghs_"):
            repos = _get_all_pages(base_url, "/installation/repositories", token, items_key="repositories")
            return _owned_by(repos, owner)
        return _get_all_pages(base_url, f"/orgs/{owner}/repos", token)
    try:
        return _get_all_pages(base_url, "/installation/repositories", token, items_key="repositories")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            # `type` is mutually exclusive with `affiliation` on this endpoint (GitHub answers 422),
            # and `all` is its default anyway.
            return _get_all_pages(base_url, "/user/repos?affiliation=owner", token)
        raise


def is_excluded(name: str, patterns: list[str] | tuple[str, ...]) -> bool:
    """Whether a repository name matches an org's scoring exclusions: exact names or ``*``/``?`` globs, compared
    case-insensitively (GitHub repository names are)."""
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, p.lower()) for p in patterns)


def run_all_checks(
    owner: str,
    token: str,
    base_url: str = "https://api.github.com",
    account_type: str = "Organization",
    include_hygiene: bool = True,
    stored_identity: dict | None = None,
    exclude_repos: list[str] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Run every check and return the per-check results.

    ``repo_list_failed`` is True when the repository list could not be read: the checks that need it errored, and
    any that passed say nothing about the repositories. ``repo_reads_failed`` is True when it was read but the
    per-repository security checks could then read no repository (hygiene checks are not consulted).

    ``on_progress(done, total, label)`` is called on the calling thread once the repository list is fetched
    (``done`` 0) and after each check finishes (``label`` is that check's title). A callback that raises is
    ignored: reporting progress must never fail a scan.

    ``exclude_repos`` (names or globs, see ``is_excluded``) drops matching repositories before any check sees the
    list, so they affect neither results nor score; the response names the ones dropped (``excluded_repos``).

    `include_hygiene=False` skips the repo-hygiene checks entirely: they are the expensive ones
    (a tree, branch and file lookups per repo), so callers that wouldn't score them shouldn't pay.

    ``stored_identity`` (``{"members": [...], "collaborators": [...]}``, read from Clevis's own tables by the caller)
    adds the identity checks, which make no GitHub calls; omit it for an account Clevis holds no such data for."""
    with shared_client():
        return _run_checks(
            owner, token, base_url, account_type, include_hygiene, stored_identity, exclude_repos or [], on_progress
        )


def _run_checks(
    owner: str, token: str, base_url: str, account_type: str, include_hygiene: bool,
    stored_identity: dict | None = None, exclude_repos: list[str] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict:
    def report(done: int, label: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(done, len(checks), label)
        except Exception:
            logger.warning("scan progress callback failed", exc_info=True)

    if stored_identity is not None and exclude_repos:
        # Collaborator rows name "owner/repo": an excluded repository's outside admins must not fail the score either.
        stored_identity = {
            **stored_identity,
            "collaborators": [
                c for c in stored_identity.get("collaborators", [])
                if not is_excluded(str(c.get("repo", "")).rsplit("/", 1)[-1], exclude_repos or [])
            ],
        }
    checks = [
        OrgMFARequired(),
        BranchProtectionEnabled(),
        SecretScanningEnabled(),
        DependabotAlertsCheck(),
        CodeScanningCheck(),
        DefaultBranchNoForcePushCheck(),
        *(cls() for cls in HYGIENE_CHECKS if include_hygiene),
        *(identity_checks(stored_identity) if stored_identity is not None else []),
    ]

    # The prefetch feeds the per-repo checks. If it fails they degrade to per-check "error" results,
    # but a check that doesn't read the repo list (org MFA) still runs on its own: a transient
    # failure here must not also fail a check that never needed it.
    repos: list = []
    excluded: list[str] = []
    prefetch_failed = False
    try:
        fetched = _fetch_repos(base_url, owner, token, account_type)
    except Exception:
        logger.exception("failed to fetch repo list for %s", owner)
        prefetch_failed = True
    else:
        # Archived repos are read-only: nothing "Fix this" can change, so they don't count against
        # the score. (Empty repos are handled per check: their default branch doesn't exist.)
        repos = [r for r in fetched if not r.get("archived")]
        if exclude_repos:
            excluded = sorted(r["name"] for r in repos if is_excluded(r["name"], exclude_repos))
            repos = [r for r in repos if not is_excluded(r["name"], exclude_repos)]

    results = []
    unread: list[bool | None] = []  # one per check that asked GitHub about each repo
    report(0, "Repositories listed")
    for check in checks:
        if prefetch_failed and check.requires_repos:
            output = {"status": "error", "value": "Check failed: could not fetch repository list"}
        else:
            try:
                output = check.run(owner=owner, token=token, base_url=base_url, repos=repos, account_type=account_type)
            except Exception:
                logger.exception("check %s failed", check.metadata.check_id)
                output = {
                    "status": "error",
                    "value": f"Check failed: {check.metadata.check_id}",
                    "unread": True,
                }
        if check.reads_each_repo and repos:
            unread.append(output.get("unread", False))
        results.append({
            "id": check.metadata.check_id,
            "title": check.metadata.title,
            "severity": check.metadata.severity,
            "remediation": check.metadata.remediation,
            "informational": check.metadata.informational,
            "guide": asdict(check.metadata.guidance) if check.metadata.guidance else None,
            "status": output["status"],
            "value": output["value"],
        })
        report(len(results), check.metadata.title)
    return {
        "checks": results, "repo_count": len(repos), "excluded_repos": excluded, "repo_list_failed": prefetch_failed,
        # At least one check was refused every read, and none of the others got one.
        "repo_reads_failed": True in unread and False not in unread,
    }
