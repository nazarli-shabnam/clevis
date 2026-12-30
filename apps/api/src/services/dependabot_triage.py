"""Auto-triage low-risk Dependabot PRs.

High-risk (approving/merging is hard to undo), so every safety rail is on by default:
per-repo opt-in (default disabled), ``mode`` defaults to ``approve_only``, and a PR is
only acted on when all of: author is dependabot[bot], every commit is Dependabot's own and
signature-verified, not draft, patch-level bump only (read from those signed commit messages,
since anyone with write access can edit the PR body; a repo may also allow minor bumps of direct development
dependencies and block packages by name, both read from the same messages), all checks green, and no pending/requested human review. Capped per-run (default 5);
every acted-on or failed decision is audit-logged individually, skips as one summary row
per repo (``audit_decisions``).

Requires ``pull_requests: write`` (approve) + ``contents: write`` (merge); a 403 becomes
a 400 pointing at docs/self-hosting.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

import httpx
import yaml
from sqlalchemy.orm import Session

from src.repositories import audit_repo
from src.services.github_client import GitHubClient

DEPENDABOT_LOGIN = "dependabot[bot]"
NOT_DEPENDABOT_REASON = "not a Dependabot PR"
MODE_APPROVE_ONLY = "approve_only"
MODE_APPROVE_AND_MERGE = "approve_and_merge"
MODES = (MODE_APPROVE_ONLY, MODE_APPROVE_AND_MERGE)
DEFAULT_CAP = 5

# Dependabot commit messages open with e.g. "Bumps [lodash](...) from 4.17.20 to 4.17.21.".
# A grouped PR has several such lines ("Updates `x` from ... to ...", "Updates `y` ...").
# The trailing (?![.\w-]) rejects a 4-part or pre-release target ("1.2.3.4", "1.2.3-rc1")
# so those fall through to "undeterminable" -> skip.
_BUMP_RE = re.compile(
    r"\bfrom\s+v?(\d+\.\d+\.\d+)\s+to\s+v?(\d+\.\d+\.\d+)(?![-\w]|\.\d)",
    re.IGNORECASE,
)

# Any "Bumps/Updates ... from X to Y" line, to catch update lines `_BUMP_RE` can't
# classify (pre-release, 4-part, bare Action bumps) -- those must fail closed, not drop.
_UPDATE_LINE_RE = re.compile(
    r"\b(?:bumps|updates)\b.+?\bfrom\s+\S+\s+to\s+\S+|^\s*updates\s+`[^`]+`\s+to\s+\S+", re.IGNORECASE
)


@dataclass
class Decision:
    number: int | None
    title: str
    action: str  # approved | merged | merge_failed | would_approve | would_merge | skipped | error
    reason: str = ""


_MAX_SKIP_REASONS = 10

_REVIEW_VERDICTS = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def audit_decisions(db: Session, actor: str, repo: str, decisions: list[Decision], tenant_id: int) -> None:
    """Audit one repo's run: each acted-on or failed decision as its own row, every skip together as a single
    ``dependabot_triage.skipped`` row (count plus the most common reasons). A repo with dozens of PRs this
    does not touch would otherwise add dozens of rows per run to a table that is never purged."""
    skips: dict[str, int] = {}
    for d in decisions:
        if d.action == "skipped":
            skips[d.reason] = skips.get(d.reason, 0) + 1
            continue
        # audit_repo.write commits per call, so a decision already acted on GitHub is never left unaudited.
        audit_repo.write(
            db, actor, f"dependabot_triage.{d.action}", f"{repo}#{d.number}" if d.number else repo,
            {"reason": d.reason}, tenant_id=tenant_id,
        )
    if skips:
        top = sorted(skips.items(), key=lambda kv: -kv[1])[:_MAX_SKIP_REASONS]
        audit_repo.write(
            db, actor, "dependabot_triage.skipped", repo,
            {"count": sum(skips.values()), "reasons": dict(top)}, tenant_id=tenant_id,
        )


def _bump_is_patch(body: str) -> bool | None:
    """``True`` only when every "from X.Y.Z to X.Y.Z" line in the text is a same-major,
    same-minor, non-decreasing patch bump. ``None`` when the body has no recognisable
    bump line at all (caller skips — fail closed). A grouped PR that bundles a minor/
    major bump alongside a patch one returns ``False``, not ``True``."""
    seen_update_line = False
    seen_patch = False
    seen_non_patch = False  # a line we could parse and know is not a patch bump
    seen_unparseable = False  # an update line whose targets we can't classify at all
    for line in (body or "").splitlines():
        if not _UPDATE_LINE_RE.search(line):
            continue
        seen_update_line = True
        matches = _BUMP_RE.findall(line)
        if not matches:
            seen_unparseable = True
            continue
        for old_s, new_s in matches:
            old = tuple(int(x) for x in old_s.split("."))
            new = tuple(int(x) for x in new_s.split("."))
            if old[0] == new[0] and old[1] == new[1] and new[2] >= old[2]:
                seen_patch = True
            else:
                seen_non_patch = True

    if not seen_update_line:
        return None
    if seen_non_patch:
        return False
    # An unparseable line bundled alongside a real patch bump must reject the PR, not ride
    # along on the patch line. On its own it's just "undeterminable" -> caller skips.
    if seen_unparseable:
        return False if seen_patch else None
    return True if seen_patch else None


# Dependabot ends each commit message with a YAML block describing what it updated.
_TRAILER_RE = re.compile(r"^---\r?\nupdated-dependencies:\r?\n.*?^\.\.\.\r?$", re.MULTILINE | re.DOTALL)
_DEV_TYPE = "direct:development"
_PATCH_OR_MINOR = ("version-update:semver-patch", "version-update:semver-minor")


@dataclass(frozen=True)
class Policy:
    """A repository's extra triage rules. The defaults are patch-only with nothing blocked."""

    blocked_packages: tuple[str, ...] = ()
    allow_dev_minor: bool = False

    @classmethod
    def from_extra(cls, extra: dict | None) -> "Policy":
        extra = extra or {}
        return cls(tuple(extra.get("blocked_packages") or ()), extra.get("allow_dev_minor") is True)


def _updated_dependencies(messages: list[str]) -> list[dict] | None:
    """Every entry of the ``updated-dependencies`` blocks, or ``None`` when any commit lacks one or one cannot be read:
    a commit without a readable block could be updating anything."""
    entries: list[dict] = []
    for message in messages:
        blocks = _TRAILER_RE.findall(message)
        if not blocks:
            return None
        for block in blocks:
            try:
                found = yaml.safe_load(block.rstrip().removesuffix("..."))["updated-dependencies"]
            except (yaml.YAMLError, TypeError, KeyError):
                return None
            if not found or not all(isinstance(e, dict) and e.get("dependency-name") for e in found):
                return None
            entries.extend(found)
    return entries or None


def _name_forms(name: str) -> set[str]:
    """How one package can be written: lower-cased, without Python extras (``uvicorn[standard]``), and with runs of
    ``-``, ``_`` and ``.`` as ``-``, which is how Dependabot normalises Python names."""
    base = re.sub(r"\[[^\]]*\]$", "", name.lower())
    return {base, re.sub(r"[-_.]+", "-", base)}


def _is_blocked(name: str, blocked: tuple[str, ...]) -> bool:
    return any(
        fnmatchcase(form, pattern)
        for form in _name_forms(name)
        for entry in blocked
        for pattern in _name_forms(entry)
    )


def _is_dev_minor(messages: str, entries: list[dict] | None) -> bool:
    """A bump that is not patch-only but may still be acted on: every update is patch or minor, each minor one is a
    direct development dependency, and every "from ... to ..." line stays within one non-zero major version
    (a 0.x minor is a breaking change by convention), and each updated package needs such a line naming it."""
    if entries is None:
        return False
    for entry in entries:
        if entry.get("update-type") not in _PATCH_OR_MINOR:
            return False
        if entry["update-type"] == "version-update:semver-minor" and entry.get("dependency-type") != _DEV_TYPE:
            return False
    lines = [line for line in messages.splitlines() if _UPDATE_LINE_RE.search(line)]
    if not lines:
        return False
    for line in lines:
        bumps = _BUMP_RE.findall(line)
        if not bumps:
            return False
        minor = False
        for old_s, new_s in bumps:
            old, new = old_s.split("."), new_s.split(".")
            if old[0] != new[0] or (old[0] == "0" and old[1] != new[1]) or [int(n) for n in new] < [int(n) for n in old]:
                return False
            minor = minor or old[1] != new[1]
        if minor:
            # The trailer must agree with the text: what a minor line names is a minor development dependency.
            named = [e for e in entries if _names(line, e)]
            if not named or any(e.get("dependency-type") != _DEV_TYPE for e in named):
                return False
            if not any(e["update-type"] == "version-update:semver-minor" for e in named):
                return False
    # An entry without its own line has versions nobody checked.
    return all(any(_names(line, e) for line in lines) for e in entries)


def _names(line: str, entry: dict) -> bool:
    name = re.escape(str(entry["dependency-name"]))
    return re.search(rf"(?<![\w./@-]){name}(?![\w/@-]|\.\w)", line, re.IGNORECASE) is not None


# GitHub lists at most this many commits of a PR, so a list this long may be cut off.
_COMMITS_LIMIT = 250


def _own_commit_messages(client: GitHubClient, owner: str, repo: str, pr: dict) -> list[str] | None:
    """The messages of the PR's commits, or ``None`` unless every one of them is Dependabot's: authored by it,
    committed by it or by GitHub, and signature-verified, with the list complete and ending at the head we act on.
    The author is only a claim, and a signature only vouches for the committer: anyone can sign a commit of their
    own that names ``dependabot[bot]`` as its author.
    The PR author stays ``dependabot[bot]`` when someone else pushes to its branch, so it proves nothing."""
    commits = client.request_paginated(f"/repos/{owner}/{repo}/pulls/{pr['number']}/commits")
    if not commits or len(commits) >= _COMMITS_LIMIT:
        return None
    for commit in commits:
        if (commit.get("author") or {}).get("login") != DEPENDABOT_LOGIN:
            return None
        if (commit.get("committer") or {}).get("login") not in (DEPENDABOT_LOGIN, "web-flow"):
            return None
        if not ((commit.get("commit") or {}).get("verification") or {}).get("verified"):
            return None
    if commits[-1].get("sha") != (pr.get("head") or {}).get("sha"):
        return None
    return [(c.get("commit") or {}).get("message") or "" for c in commits]


def _checks_all_green(client: GitHubClient, owner: str, repo: str, sha: str) -> bool:
    """Every check-run and every classic commit status on ``sha`` passed (a check-run may also be neutral or
    skipped). Requires at least one actual success -- a head SHA with no CI, or only skipped runs, is not-green. If GitHub
    reports more check-runs than the one page fetched, they can't all be verified, so
    not green."""
    runs = client.request(
        "GET", f"/repos/{owner}/{repo}/commits/{sha}/check-runs", params={"per_page": 100}
    )
    check_runs = runs.get("check_runs", []) if isinstance(runs, dict) else []
    total = runs.get("total_count", len(check_runs)) if isinstance(runs, dict) else 0
    if total > len(check_runs):
        return False  # a failing run could be hiding on a page we didn't fetch
    for run in check_runs:
        if run.get("status") != "completed":
            return False
        if run.get("conclusion") not in ("success", "neutral", "skipped"):
            return False

    status = client.request("GET", f"/repos/{owner}/{repo}/commits/{sha}/status")
    state = status.get("state") if isinstance(status, dict) else None
    statuses = status.get("statuses", []) if isinstance(status, dict) else []
    if statuses and state != "success":
        return False

    return any(run.get("conclusion") == "success" for run in check_runs) or bool(statuses)


_APPROVAL_BODY = "Auto-approved by Clevis: patch-level Dependabot bump, all checks green."
_DEV_MINOR_APPROVAL_BODY = "Auto-approved by Clevis: minor development-dependency bump, all checks green."


def _review_state(client: GitHubClient, owner: str, repo: str, pr: dict) -> tuple[bool, bool]:
    """(a human review blocks, Clevis already approved this PR). Clevis's own approval is
    recognised by its fixed review body, independent of which token/bot identity posted it."""
    if pr.get("requested_reviewers") or pr.get("requested_teams"):
        return True, False
    reviews = client.request_paginated(f"/repos/{owner}/{repo}/pulls/{pr['number']}/reviews")
    # The list is chronological and a comment does not change a reviewer's verdict, so the last verdict per reviewer
    # stands. A deleted account has no login: its review is kept on its own, or one could cancel another's.
    verdicts = {
        (r.get("user") or {}).get("login") or i: r["state"]
        for i, r in enumerate(reviews)
        if r.get("state") in _REVIEW_VERDICTS
    }
    blocked = "CHANGES_REQUESTED" in verdicts.values()
    approved = any(r.get("state") == "APPROVED" and r.get("body") in (_APPROVAL_BODY, _DEV_MINOR_APPROVAL_BODY) for r in reviews)
    return blocked, approved


def _evaluate(
    client: GitHubClient, owner: str, repo: str, pr: dict, policy: Policy
) -> tuple[str | None, bool, str]:
    """(skip-reason or ``None`` when eligible, whether Clevis already approved it, the approval text)."""
    body = _APPROVAL_BODY
    if (pr.get("user") or {}).get("login") != DEPENDABOT_LOGIN:
        return NOT_DEPENDABOT_REASON, False, body
    if pr.get("draft"):
        return "draft PR", False, body
    per_commit = _own_commit_messages(client, owner, repo, pr)
    if per_commit is None:
        return "has commits that are not verified Dependabot commits", False, body
    messages = "\n".join(per_commit)
    patch = _bump_is_patch(messages)
    if patch is None:
        return "could not determine the bump level from the commit messages", False, body
    entries = _updated_dependencies(per_commit)
    if policy.blocked_packages:
        if entries is None:
            return "could not determine which packages are updated", False, body
        for entry in entries:
            name = str(entry["dependency-name"])
            if _is_blocked(name, policy.blocked_packages):
                return f"blocked package: {name.lower()}", False, body
    # Dependabot's own metadata outranks the version text: a minor or major entry is not a patch bump.
    if patch and any(e.get("update-type") not in (None, "version-update:semver-patch") for e in entries or ()):
        patch = False
    if not patch:
        if not (policy.allow_dev_minor and _is_dev_minor(messages, entries)):
            return "not a patch-level bump", False, body
        body = _DEV_MINOR_APPROVAL_BODY
    sha = (pr.get("head") or {}).get("sha")
    if not sha or not _checks_all_green(client, owner, repo, sha):
        return "checks are not all green", False, body
    blocked, approved = _review_state(client, owner, repo, pr)
    if blocked:
        return "a human review is pending or requested changes", approved, body
    return None, approved, body


def triage(
    client: GitHubClient,
    owner: str,
    repo: str,
    *,
    enabled: bool,
    mode: str,
    merge_method: str = "squash",
    cap: int = DEFAULT_CAP,
    dry_run: bool = False,
    policy: Policy = Policy(),
) -> list[Decision]:
    """One repo. Returns a decision per open PR (acted on, or skipped-with-reason).
    ``enabled=False`` short-circuits to an empty list."""
    if not enabled:
        return []

    prs = client.request_paginated(
        f"/repos/{owner}/{repo}/pulls", params={"state": "open"}
    )
    decisions: list[Decision] = []
    acted = 0
    for pr in prs:
        number, title = pr.get("number"), pr.get("title", "")
        try:
            acted += _triage_pr(client, owner, repo, pr, decisions, mode=mode, merge_method=merge_method,
                                cap_reached=acted >= cap, dry_run=dry_run, policy=policy)
        except httpx.HTTPStatusError:
            # Nothing acted on yet in this repo: let the caller classify the error (e.g. a 403
            # permission hint). Otherwise keep the approvals/merges already made so they are
            # returned and audited, and stop this repo.
            if not any(d.action in _WRITE_ACTIONS for d in decisions):
                raise
            decisions.append(Decision(number, title, "error", "GitHub API error; stopped this repo"))
            break
        except httpx.RequestError:
            if not any(d.action in _WRITE_ACTIONS for d in decisions):
                raise
            decisions.append(Decision(number, title, "error", "GitHub API unreachable; stopped this repo"))
            break

    return decisions


_WRITE_ACTIONS = ("approved", "merged", "merge_failed")


def _triage_pr(
    client: GitHubClient, owner: str, repo: str, pr: dict, decisions: list[Decision], *,
    mode: str, merge_method: str, cap_reached: bool, dry_run: bool, policy: Policy,
) -> int:
    """Appends this PR's decision(s); returns 1 if it counts against the per-run cap."""
    number, title = pr.get("number"), pr.get("title", "")
    reason, already_approved, approval_body = _evaluate(client, owner, repo, pr, policy)
    will_merge = mode == MODE_APPROVE_AND_MERGE
    if reason is None and already_approved and not will_merge:
        reason = "already approved by Clevis"
    if reason is not None:
        decisions.append(Decision(number, title, "skipped", reason))
        return 0
    if cap_reached:
        decisions.append(Decision(number, title, "skipped", "per-run cap reached"))
        return 0

    if dry_run:
        decisions.append(Decision(number, title, "would_merge" if will_merge else "would_approve"))
        return 1

    approved_now = False
    if not already_approved:
        client.request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{number}/reviews",
            # Pinned: an approval must not count for a commit pushed after the checks above.
            json={"event": "APPROVE", "body": approval_body, "commit_id": (pr.get("head") or {}).get("sha")},
        )
        approved_now = True
    if will_merge:
        try:
            # Pin the merge to the head commit whose checks were verified green: if a new
            # commit landed since, GitHub rejects the merge (409) instead of merging unchecked code.
            client.request(
                "PUT",
                f"/repos/{owner}/{repo}/pulls/{number}/merge",
                json={"merge_method": merge_method, "sha": (pr.get("head") or {}).get("sha")},
            )
            decisions.append(Decision(number, title, "merged"))
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            # The approval already landed on GitHub -- record it as its own decision
            # and report the merge failure separately, rather than discarding it.
            if isinstance(exc, httpx.HTTPStatusError):
                detail = f"the merge request failed: {exc.response.status_code}"
            else:
                detail = "the merge request could not be sent, so the merge outcome is unknown"
            if approved_now:
                decisions.append(Decision(number, title, "approved"))
            decisions.append(
                Decision(number, title, "merge_failed", f"approved, but {detail}")
            )
    else:
        decisions.append(Decision(number, title, "approved"))
    return 1
