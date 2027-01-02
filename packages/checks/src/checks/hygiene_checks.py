"""Repository-hygiene checks: CODEOWNERS, SECURITY.md, license, stale branches, unpinned Actions, a default-branch
ruleset requiring review or status checks, protection rules on production environments, the organization's
default workflow token permissions, secret-scanning push protection, and a required approving review on the default
branch.

All informational (`CheckMetadata.informational`): they don't affect the score unless the instance
opts in, and `analytics_service` only runs them at all when it will score them (see `run_all_checks`).

Scan cost is bounded: only the `_MAX_REPOS` most recently pushed active repos are inspected
(`sampled` in the result says when that cut repos off), each repo's file tree is fetched once and
shared by the file-presence and workflow checks, and the branch/workflow lookups are capped per repo.
"""

from __future__ import annotations

import base64
import re
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx

from checks.base import Check, CheckMetadata
from checks import github_checks as _gh

_MAX_REPOS = 15
_MAX_BRANCH_LOOKUPS = 5
_MAX_WORKFLOW_FILES = 5
_WORKERS = 8
STALE_DAYS = 90
# Actions from these owners are treated as first-party (still worth pinning, but not "third-party").
_FIRST_PARTY_OWNERS = {"actions", "github"}

_USES_RE = re.compile(r"^\s*-?\s*uses:\s*['\"]?([^\s'\"#]+)", re.MULTILINE)
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Key under which one scan's per-repo tree lookup is memoized on the repo dict the runner shares
# between checks, so CODEOWNERS/SECURITY.md/workflows cost one tree request per repo, not three.
_TREE_KEY = "_hygiene_paths"
# Set on the repo dict by a check that had to look at only part of a repo (e.g. only some branches), so
# `run` can report `sampled` for it the same way it does when only some repos were inspected. The runner
# shares one repo list across checks, so the key carries the check id: one check's partial view must not
# mark another check (which saw the whole repo) as sampled.
_PARTIAL_KEY = "_hygiene_partial:"
_BRANCHES_PAGE_SIZE = 100


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _repo_paths(base_url: str, owner: str, repo: dict, token: str) -> tuple[set[str], bool] | None:
    """(file paths on the default branch, whether GitHub truncated the tree), or None for an empty repo."""
    if _TREE_KEY in repo:
        return repo[_TREE_KEY]
    try:
        tree = _gh._get(
            f"{base_url}/repos/{_gh._repo_api_path(owner, repo)}/git/trees/{quote(str(repo.get('default_branch')), safe='')}?recursive=1", token
        )
    except httpx.HTTPStatusError as exc:
        # 409: empty repository. 404 only means "empty" when there is no default branch to look up;
        # otherwise it's a failed request (missing tree permission, vanished branch) -> unknown.
        if exc.response.status_code == 409 or (exc.response.status_code == 404 and not repo.get("default_branch")):
            repo[_TREE_KEY] = None
            return None
        raise
    result = ({e["path"] for e in tree.get("tree", []) if e.get("type") == "blob"}, bool(tree.get("truncated")))
    repo[_TREE_KEY] = result
    return result


class _PerRepoCheck(Check):
    """Runs `_inspect` over a bounded sample of repos and aggregates pass/fail like the other checks.

    `_inspect` returns (ok, extra): ok is True/False for evaluable repos, None when the repo can't be
    judged (API error); `extra` is a count to total up (stale branches, unpinned uses), or 0.
    """

    def _inspect(self, base_url: str, owner: str, repo: dict, token: str) -> tuple[bool | None, int]:
        raise NotImplementedError

    def run(
        self,
        owner: str,
        token: str,
        base_url: str = "https://api.github.com",
        repos: list | None = None,
        account_type: str = "Organization",
    ) -> dict:
        if repos is None:
            repos = _gh._get_all_pages(base_url, f"/orgs/{owner}/repos", token)
        active = [r for r in repos if not r.get("archived")]
        if not active:
            return {"status": "not_applicable", "value": {"checked": 0, "missing": 0, "unknown": 0, "sampled": 0}}
        active.sort(key=lambda r: r.get("pushed_at") or "", reverse=True)
        sample = active[:_MAX_REPOS]

        def safe(repo: dict) -> tuple[bool | None, int]:
            try:
                return self._inspect(base_url, owner, repo, token)
            except (httpx.HTTPError, KeyError, ValueError):
                # A malformed response for one repo (missing key, bad base64) makes that repo unknown, not the whole check an error.
                return None, 0

        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            outcomes = list(pool.map(safe, sample))

        # `None` = unknown (API error); `skip` repos (empty) report ok=True with no extra, so they pass.
        unknown = sum(1 for ok, _ in outcomes if ok is None)
        evaluable = [o for o in outcomes if o[0] is not None]
        if not evaluable:
            return {"status": "error", "value": {"checked": 0, "missing": 0, "unknown": unknown, "sampled": 0}}
        missing = sum(1 for ok, _ in evaluable if not ok)
        value = {
            "checked": len(evaluable),
            "missing": missing,
            "unknown": unknown,
            "sampled": 1 if len(active) > _MAX_REPOS or any(r.get(_PARTIAL_KEY + self.metadata.check_id) for r in sample) else 0,
        }
        extra_total = sum(extra for _, extra in evaluable)
        if extra_total:
            value[self.extra_label] = extra_total
        if missing == 0 and unknown > 0:
            # Same as the core checks: a clean result from only the repos we could inspect is not a pass.
            return {"status": "error", "value": value}
        return {"status": "pass" if missing == 0 else "fail", "value": value}

    extra_label = "count"


class _FilePresentCheck(_PerRepoCheck):
    paths: tuple[str, ...] = ()

    def _inspect(self, base_url, owner, repo, token):
        found = _repo_paths(base_url, owner, repo, token)
        if found is None:
            return True, 0  # empty repository: nothing to require
        present, truncated = found
        if any(p in present for p in self.paths):
            return True, 0
        # A truncated tree may simply not list the file, so don't call that a miss.
        return (None if truncated else False), 0


class CodeownersPresent(_FilePresentCheck):
    metadata = CheckMetadata(
        check_id="repository_codeowners_present",
        title="CODEOWNERS file present",
        severity="low",
        remediation="Add a CODEOWNERS file (.github/CODEOWNERS) so reviews are routed to owners.",
        informational=True,
    )
    paths = ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS")


class SecurityPolicyPresent(_FilePresentCheck):
    metadata = CheckMetadata(
        check_id="repository_security_policy_present",
        title="SECURITY.md present",
        severity="low",
        remediation="Add a SECURITY.md describing how to report vulnerabilities.",
        informational=True,
    )
    paths = ("SECURITY.md", ".github/SECURITY.md", "docs/SECURITY.md")


class LicensePresent(_FilePresentCheck):
    metadata = CheckMetadata(
        check_id="repository_license_present",
        title="License present",
        severity="low",
        remediation="Add a LICENSE file so others know how they may use the code.",
        informational=True,
    )

    paths = ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING", "UNLICENSE")

    def _inspect(self, base_url, owner, repo, token):
        # Free path: the repo listing carries GitHub's detected license. It is null for a custom or
        # unrecognized LICENSE file too, so only then fall back to looking for the file itself.
        if repo.get("license") is not None:
            return True, 0
        return super()._inspect(base_url, owner, repo, token)


class StaleBranches(_PerRepoCheck):
    metadata = CheckMetadata(
        check_id="repository_no_stale_branches",
        title=f"No branches idle for {STALE_DAYS}+ days",
        severity="low",
        remediation="Delete or merge branches that have had no commits in 90 days.",
        informational=True,
    )
    extra_label = "stale_branches"

    def _inspect(self, base_url, owner, repo, token):
        branches = _gh._get(
            f"{base_url}/repos/{_gh._repo_api_path(owner, repo)}/branches?per_page={_BRANCHES_PAGE_SIZE}", token
        )
        # Protected branches (release lines, etc.) are deliberately long-lived.
        candidates = [b for b in branches if b.get("name") != repo.get("default_branch") and not b.get("protected")]
        # Each branch costs a commit lookup, so only some are checked; say so when others were left out
        # (a full first page means there may be more branches than we even listed).
        if len(candidates) > _MAX_BRANCH_LOOKUPS or len(branches) >= _BRANCHES_PAGE_SIZE:
            repo[_PARTIAL_KEY + self.metadata.check_id] = True
        cutoff = _now() - timedelta(days=STALE_DAYS)
        stale = 0
        for b in candidates[:_MAX_BRANCH_LOOKUPS]:
            commit = _gh._get(f"{base_url}/repos/{_gh._repo_api_path(owner, repo)}/commits/{b['commit']['sha']}", token)
            when = ((commit.get("commit") or {}).get("committer") or {}).get("date")
            try:
                if when and datetime.fromisoformat(when.replace("Z", "+00:00")) < cutoff:
                    stale += 1
            except ValueError:
                continue  # one unparsable date must not make the whole check unknown
        return stale == 0, stale


def unpinned_third_party_uses(workflow_text: str, owner: str) -> list[str]:
    """`uses:` references to third-party actions that aren't pinned to a full commit SHA."""
    bad = []
    for ref in _USES_RE.findall(workflow_text):
        if ref.startswith(("./", "docker://")) or "@" not in ref:
            continue  # local action, container image, or malformed
        name, _, version = ref.partition("@")
        action_owner = name.split("/", 1)[0].lower()
        if action_owner in _FIRST_PARTY_OWNERS or action_owner == owner.lower():
            continue
        if not _SHA_RE.match(version):
            bad.append(ref)
    return bad


class UnpinnedActions(_PerRepoCheck):
    metadata = CheckMetadata(
        check_id="repository_actions_pinned_to_sha",
        title="Third-party Actions pinned to a commit SHA",
        severity="low",
        remediation="Pin third-party actions to a full commit SHA instead of a tag or branch.",
        informational=True,
    )
    extra_label = "unpinned_uses"

    def _inspect(self, base_url, owner, repo, token):
        found = _repo_paths(base_url, owner, repo, token)
        if found is None:
            return True, 0
        workflows = sorted(
            p for p in found[0] if p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml"))
        )
        # Only the first few files are read (one call each); say so when others were left out.
        if len(workflows) > _MAX_WORKFLOW_FILES:
            repo[_PARTIAL_KEY + self.metadata.check_id] = True
        files = workflows[:_MAX_WORKFLOW_FILES]
        unpinned = 0
        for path in files:
            body = _gh._get(f"{base_url}/repos/{_gh._repo_api_path(owner, repo)}/contents/{quote(path, safe='/')}", token)
            text = base64.b64decode(body.get("content", "")).decode("utf-8", errors="replace")
            unpinned += len(unpinned_third_party_uses(text, owner))
        if unpinned == 0 and found[1]:
            return None, 0  # a truncated tree may omit workflow files, so "none found" proves nothing
        return unpinned == 0, unpinned


def _gates_changes(rule: object) -> bool:
    """A ruleset rule that makes a change go through review or CI before it lands: a pull_request rule that needs at
    least one approving review (a PR with zero required approvals reviews nothing), or a status-checks rule that
    names at least one check."""
    if not isinstance(rule, dict):
        return False
    params = rule.get("parameters") or {}
    if rule.get("type") == "pull_request":
        return int(params.get("required_approving_review_count") or 0) >= 1
    if rule.get("type") == "required_status_checks":
        return bool(params.get("required_status_checks"))
    return False


def _requires_approval(rule: object) -> bool:
    return isinstance(rule, dict) and rule.get("type") == "pull_request" and _gates_changes(rule)


_PRODUCTION_ENVIRONMENTS = {"production", "prod"}


class DefaultBranchRulesetRequired(_PerRepoCheck):
    """The classic-protection check cannot see rulesets, and many orgs now use only those: this reads the
    rules GitHub reports as *active* on the default branch (repository and organization rulesets alike)."""

    metadata = CheckMetadata(
        check_id="repository_default_branch_ruleset_required",
        title="Default branch ruleset requires review or status checks",
        severity="medium",
        remediation=(
            "Add an active repository or organization ruleset for the default branch that requires at least one "
            "approving review or named status checks."
        ),
        informational=True,
    )

    def _inspect(self, base_url, owner, repo, token):
        branch = repo.get("default_branch")
        if not branch:
            return True, 0  # empty repository: no branch to protect
        try:
            rules = _gh._branch_rules(base_url, _gh._repo_api_path(owner, repo), branch, token)
            if rules is None:  # an empty repository has nothing to protect, whatever the plan
                _gh._get(f"{base_url}/repos/{_gh._repo_api_path(owner, repo)}/branches/{_gh._q(branch)}", token)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return True, 0  # the branch does not exist yet (empty repository)
            raise
        return any(_gates_changes(r) for r in rules or []), 0


class DefaultBranchRequiresReview(_PerRepoCheck):
    """Protection alone lets anyone with write access push straight to the default branch; a required approving
    review is the control that gates a change. Passes on either an active ruleset ``pull_request`` rule or classic
    branch protection with at least one required approval, so a repo that has neither (protected or not) is
    reported. A repo whose classic protection the token may not read (no admin) is unknown, not a failure."""

    metadata = CheckMetadata(
        check_id="repository_default_branch_requires_review",
        title="Default branch requires an approving pull-request review",
        severity="medium",
        remediation=(
            "Require at least one approving pull-request review on the default branch, in branch protection "
            "(repository Settings -> Branches) or in a ruleset (Settings -> Rules)."
        ),
        informational=True,
    )

    def _inspect(self, base_url, owner, repo, token):
        branch = repo.get("default_branch")
        if not branch:
            return True, 0  # empty repository: no branch to protect
        path = f"/repos/{_gh._repo_api_path(owner, repo)}"
        try:
            rules = _gh._branch_rules(base_url, _gh._repo_api_path(owner, repo), branch, token)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return True, 0  # the branch does not exist yet (empty repository)
            raise
        if any(_requires_approval(r) for r in rules or []):
            return True, 0
        try:
            protection = _gh._get(f"{base_url}{path}/branches/{_gh._q(branch)}/protection", token)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404 and not _gh._plan_unavailable(exc):
                raise
            # No classic protection, protection the token may not read (GitHub hides it behind the same 404), or no
            # branch at all: an empty repository keeps a default_branch name, and the rules endpoint answers for
            # branches that do not exist.
            try:
                details = _gh._get(f"{base_url}{path}/branches/{_gh._q(branch)}", token)
            except httpx.HTTPStatusError as branch_exc:
                if branch_exc.response.status_code == 404:
                    return True, 0
                raise
            if (details.get("protection") or {}).get("enabled"):
                return None, 0
            return False, 0
        reviews = protection.get("required_pull_request_reviews") or {}
        return int(reviews.get("required_approving_review_count") or 0) >= 1, 0


class ProductionEnvironmentProtected(_PerRepoCheck):
    metadata = CheckMetadata(
        check_id="repository_production_environment_protected",
        title="Production environments require reviewers and restrict branches",
        severity="medium",
        remediation=(
            "For environments named production or prod, add required reviewers and limit deployments to "
            "protected or selected branches (repository Settings -> Environments)."
        ),
        informational=True,
    )
    extra_label = "unprotected_environments"

    def _inspect(self, base_url, owner, repo, token):
        try:
            environments = _gh._get_all_pages(
                base_url, f"/repos/{_gh._repo_api_path(owner, repo)}/environments", token, items_key="environments"
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return True, 0  # GitHub answers 404 where environments are unavailable: nothing to protect
            raise
        unprotected = 0
        for env in environments:
            if str(env.get("name", "")).lower() not in _PRODUCTION_ENVIRONMENTS:
                continue
            reviewers = any(r.get("type") == "required_reviewers" for r in env.get("protection_rules") or [])
            if not (reviewers and env.get("deployment_branch_policy")):
                unprotected += 1
        return unprotected == 0, unprotected


class SecretScanningPushProtection(Check):
    """Whether secret-scanning push protection (blocking a push that contains a secret) is on.

    Reads ``security_and_analysis.secret_scanning_push_protection`` from the repo list the scan already holds, so it
    costs no GitHub calls. Like ``SecretScanningEnabled``, a repo whose ``security_and_analysis`` GitHub withheld
    (the caller lacks admin on it) is unknown, not a pass."""

    metadata = CheckMetadata(
        check_id="repository_secret_scanning_push_protection",
        title="Secret scanning push protection enabled",
        severity="medium",
        remediation=(
            "Enable push protection so pushes containing secrets are blocked: repository Settings -> Advanced "
            "Security -> Push protection (or enable it for every repository under the organization's "
            "Code security settings)."
        ),
        informational=True,
    )

    def run(self, owner, token, base_url="https://api.github.com", repos=None, account_type="Organization") -> dict:
        if repos is None:
            repos = _gh._get_all_pages(base_url, f"/orgs/{owner}/repos", token)
        active = [r for r in repos if not r.get("archived")]
        if not active:
            return {"status": "not_applicable", "value": {"enabled": 0, "total": 0}}
        enabled = unknown = 0
        disabled: list[dict] = []
        for repo in active:
            sec = repo.get("security_and_analysis")
            if not sec:
                unknown += 1
                continue
            if (sec.get("secret_scanning_push_protection") or {}).get("status") == "enabled":
                enabled += 1
            else:
                disabled.append(repo)
        total = enabled + len(disabled)
        value = {"enabled": enabled, "total": total}
        if unknown:
            value["unknown"] = unknown
        value = _gh._with_repos(value, owner, disabled)
        if total == 0 or (not disabled and unknown):
            # A clean result from only the repos we could read (or from none of them) is not a pass.
            return {"status": "error", "value": value}
        return {"status": "fail" if disabled else "pass", "value": value}


class OrgWorkflowTokenPermissions(Check):
    """The organization's default ``GITHUB_TOKEN`` permissions for workflows (one call, org level).

    A workflow token that is read-write by default, or that may approve pull requests, lets one compromised or
    malicious workflow change code and merge its own change: a common supply-chain weakness, and the natural
    companion of the unpinned-Actions check. Individual repos can override the org default, so this reports the
    default, not every repo."""

    metadata = CheckMetadata(
        check_id="organization_workflow_token_read_only",
        title="Workflows get a read-only GITHUB_TOKEN by default",
        severity="medium",
        remediation=(
            "Set the organization's default workflow permissions to read-only and untick \"Allow GitHub Actions to "
            "create and approve pull requests\" (organization Settings -> Actions -> General -> Workflow permissions); "
            "grant write access per workflow with a `permissions:` block."
        ),
        informational=True,
    )
    requires_repos = False  # org-level: reads /orgs/{owner}/actions/permissions/workflow, never the repo list

    def run(self, owner, token, base_url="https://api.github.com", repos=None, account_type="Organization") -> dict:
        if account_type == "User":
            return {"status": "not_applicable", "value": "Org workflow permissions do not apply to personal accounts"}
        try:
            settings = _gh._get(f"{base_url}/orgs/{owner}/actions/permissions/workflow", token)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (403, 404):
                return {
                    "status": "error",
                    "value": "Token cannot read the organization's Actions workflow permissions. A GitHub App needs "
                    "organization Administration (read).",
                }
            raise
        default = settings.get("default_workflow_permissions")
        can_approve = bool(settings.get("can_approve_pull_request_reviews"))
        value = {"default_workflow_permissions": default, "can_approve_pull_request_reviews": can_approve}
        if default is None:
            return {"status": "error", "value": value}
        return {"status": "fail" if default != "read" or can_approve else "pass", "value": value}


class DependabotAlertsEnabled(_PerRepoCheck):
    """`DependabotAlertsCheck` counts repos whose alerts are off and skips them, so turning the feature off on
    the one repo with critical alerts turns that check green and raises the score. This informational check
    names those repos instead, and leaves that check's scoring alone."""

    metadata = CheckMetadata(
        check_id="repository_dependabot_alerts_enabled",
        title="Dependabot alerts enabled",
        severity="low",
        remediation="Enable Dependabot alerts for the repository (Settings -> Code security).",
        informational=True,
    )

    def __init__(self) -> None:
        self._disabled: list[dict] = []

    def _inspect(self, base_url, owner, repo, token):
        try:
            _gh._get(
                f"{base_url}/repos/{_gh._repo_api_path(owner, repo)}/dependabot/alerts?state=open&per_page=1",
                token,
            )
        except httpx.HTTPStatusError as exc:
            if _gh._feature_disabled(exc):
                # The same 403 DependabotAlertsCheck counts as "disabled": a real answer about the setting.
                self._disabled.append(repo)
                return False, 0
            # Any other 403, a 404 or a 5xx says nothing about the setting: unknown, not enabled.
            raise
        return True, 0

    def run(self, owner, token, base_url="https://api.github.com", repos=None, account_type="Organization"):
        self._disabled = []
        out = super().run(owner, token, base_url=base_url, repos=repos, account_type=account_type)
        if self._disabled:
            out["value"] = _gh._with_repos(out["value"], owner, self._disabled)
        return out


HYGIENE_CHECKS = (
    CodeownersPresent,
    SecurityPolicyPresent,
    LicensePresent,
    StaleBranches,
    UnpinnedActions,
    DefaultBranchRulesetRequired,
    ProductionEnvironmentProtected,
    DefaultBranchRequiresReview,
    SecretScanningPushProtection,
    OrgWorkflowTokenPermissions,
    DependabotAlertsEnabled,
)
