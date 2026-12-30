import httpx
from checks.runner import run_all_checks

from src.core.app_config import get_config
from src.core.config import settings


def get_account_type(owner: str, token: str, base_url: str | None = None) -> str:
    base_url = base_url or settings.github_api_base
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=20) as client:
        r = client.get(f"{base_url}/users/{owner}", headers=headers)
    r.raise_for_status()
    return r.json().get("type", "User")


def get_token_login(token: str, base_url: str | None = None) -> str | None:
    """The login a user token belongs to, or None when it has none (a GitHub App installation token
    is refused by /user with 401/403). Other failures propagate."""
    base_url = base_url or settings.github_api_base
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=20) as client:
        r = client.get(f"{base_url}/user", headers=headers)
    if r.status_code in (401, 403):
        return None
    r.raise_for_status()
    login = r.json().get("login")
    return login if isinstance(login, str) else None


def instance_scores_hygiene() -> bool:
    return get_config("score_hygiene_checks", "false") == "true"


def org_scores_hygiene(org) -> bool:
    """An org's own setting wins; NULL (never set) follows the instance-wide one."""
    override = getattr(org, "score_hygiene_checks", None)
    return override if override is not None else instance_scores_hygiene()


def org_scoring_exclusions(org) -> list[str]:
    """The repository names/globs an org leaves out of scoring; none for an org that never set any."""
    return list(getattr(org, "scoring_excluded_repos", None) or [])


def tally(checks: list[dict]) -> tuple[int, int, int | None]:
    """(scored checks, failed checks, score) for checks already stamped with ``scored``.

    No scored checks (e.g. a personal account with no repos) means nothing was assessed: report no score
    rather than a perfect one. Integer arithmetic floors the score, so 1 of 6 failed is 83 (exact 83.3)
    and float noise (0.29 * 100 = 28.999...) can't shift it."""
    scored = [c for c in checks if c["scored"]]
    failed = [c for c in scored if c["status"] in ("fail", "error")]
    score = 100 - -(-len(failed) * 100 // len(scored)) if scored else None  # ceil-divide the penalty
    return len(scored), len(failed), score


def get_overview(
    owner: str,
    token: str,
    account_type: str = "Organization",
    score_hygiene: bool | None = None,
    stored_identity: dict | None = None,
    exclude_repos: list[str] | None = None,
    on_progress=None,
) -> dict:
    """`score_hygiene` None = the instance-wide setting; callers scanning a Clevis org pass the org's.

    `stored_identity` (see services.stored_identity) adds the identity checks built from Clevis's own member and
    collaborator data; callers pass it only for a Clevis org, never for an arbitrary login."""
    base_url = settings.github_api_base
    if score_hygiene is None:
        score_hygiene = instance_scores_hygiene()
    # Unscored hygiene checks cost hundreds of GitHub calls per scan for a result that changes nothing.
    report = run_all_checks(
        owner=owner,
        token=token,
        base_url=base_url,
        account_type=account_type,
        include_hygiene=score_hygiene,
        stored_identity=stored_identity,
        exclude_repos=exclude_repos,
        on_progress=on_progress,
    )
    checks = report["checks"]
    # Stamp the policy onto each check: it is persisted with the scan, so later readers (the digest)
    # explain a stored score with the policy it was computed under, not whatever the config says now.
    for c in checks:
        c["scored"] = c["status"] != "not_applicable" and (score_hygiene or not c.get("informational"))
    total, failed, score = tally(checks)
    return {
        "owner": owner,
        "score": score,
        "total_checks": total,
        "failed_checks": failed,
        "repo_count": report["repo_count"],
        "excluded_repos": report.get("excluded_repos", []),
        "repo_list_failed": report.get("repo_list_failed", False),
        "repo_reads_failed": report.get("repo_reads_failed", False),
        "checks": checks,
    }
