"""GitHub Actions workflow policy linting + optional auto-fix PR.

Detects a small set of high-signal, well-understood dangerous patterns in a repo's
``.github/workflows/*.yml`` and — on request — opens a PR with a conservative fix.

Requires ``contents``/``pull_requests``/``workflows: write`` (GitHub blocks pushing to
``.github/workflows/**`` without the last); a 403 is surfaced by the router as a 400.
"""

from __future__ import annotations

import base64
import secrets
import binascii
import re
from dataclasses import dataclass, field

import httpx
import yaml

from src.services.github_client import GitHubClient
from src.services.github_paths import quote_branch, quote_path

_FIX_BRANCH = "clevis/workflow-lint-fix"
# Real workflow files are a few KiB. Anything far larger is not linted, so parsing a hostile file
# committed by anyone with write access can't tie up the API process.
_MAX_WORKFLOW_BYTES = 256 * 1024


@dataclass
class Finding:
    path: str
    rule: str
    severity: str  # "critical" | "high" | "warning"
    message: str
    line: int | None = None


@dataclass
class WorkflowFile:
    path: str
    text: str
    sha: str


@dataclass
class LintResult:
    findings: list[Finding] = field(default_factory=list)
    # path -> fixed text, for the files a conservative auto-fix could rewrite
    fixes: dict[str, str] = field(default_factory=dict)

    @property
    def fixable(self) -> bool:
        return bool(self.fixes)


def fetch_workflows(client: GitHubClient, owner: str, repo: str) -> list[WorkflowFile]:
    try:
        listing = client.request(
            "GET", f"/repos/{owner}/{repo}/contents/.github/workflows"
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return []  # repo has no .github/workflows directory — nothing to lint
        raise  # 403 (missing scope) etc. must reach the router, not be swallowed
    if not isinstance(listing, list):
        return []

    files: list[WorkflowFile] = []
    for entry in listing:
        name = entry.get("name", "")
        if not name.endswith((".yml", ".yaml")):
            continue
        # The listing's `url` is absolute (GitHubClient prepends the API base), so fetch by `path`.
        blob = client.request("GET", f"/repos/{owner}/{repo}/contents/{quote_path(entry['path'])}")
        try:
            text = base64.b64decode(blob.get("content", "")).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            continue
        files.append(WorkflowFile(path=entry["path"], text=text, sha=blob["sha"]))
    return files


def _file_relies_on_elevated_token(text: str) -> bool:
    # Conservative: any sign the workflow leans on `pull_request_target`'s elevated token
    # means flipping it to `pull_request` could break it — report only, don't auto-fix.
    #   - any use of the `secrets` context: `secrets.NAME`, `secrets['NAME']`, `toJSON(secrets)`
    #     and a reusable-workflow call's `secrets: inherit`;
    #   - `github.token` and the `github['token']` / `github["token"]` index forms, plus
    #     the `GITHUB_TOKEN` env name (the auto-provisioned token, whose default
    #     permissions differ between the two triggers).
    lowered = text.lower()
    return (
        re.search(r"\bsecrets\b", lowered) is not None
        or "github.token" in text
        or "github['token']" in lowered
        or 'github["token"]' in lowered
        or "GITHUB_TOKEN" in text
    )


def _declares_write_permissions(doc: dict) -> bool:
    """True if the workflow (top-level or any job) grants a write-level `permissions:`
    scope, or `write-all`. Such a workflow depends on a writable token that
    `pull_request` from a fork does not get."""

    def _perm_is_write(perms) -> bool:
        if isinstance(perms, str):
            return perms == "write-all"
        if isinstance(perms, dict):
            return any(v == "write" for v in perms.values())
        return False

    if _perm_is_write(doc.get("permissions")):
        return True
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        return any(
            isinstance(job, dict) and _perm_is_write(job.get("permissions"))
            for job in jobs.values()
        )
    return False


def _steps(job: dict) -> list:
    steps = job.get("steps")
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _checks_out_pr_head(job: dict) -> bool:
    # Only string values are inspected, never str() of a list or mapping: yaml.safe_load keeps YAML
    # aliases as shared references, and stringifying a nested alias structure expands it in full (a
    # few hundred bytes of anchors can stand for billions of elements).
    for step in _steps(job):
        uses = step.get("uses")
        if not isinstance(uses, str) or not uses.startswith("actions/checkout"):
            continue
        with_ = step.get("with")
        ref = with_.get("ref") if isinstance(with_, dict) else None
        if not isinstance(ref, str):
            continue
        if any(
            token in ref
            for token in (
                "github.event.pull_request.head",
                "github.head_ref",
                "github.event.pull_request.merge_commit_sha",
            )
        ):
            return True
    return False


def lint(wf: WorkflowFile) -> LintResult:
    result = LintResult()
    if len(wf.text.encode("utf-8")) > _MAX_WORKFLOW_BYTES:
        result.findings.append(
            Finding(
                wf.path,
                "unparseable",
                "warning",
                f"Workflow file is larger than {_MAX_WORKFLOW_BYTES // 1024} KiB and was not linted",
            )
        )
        return result
    try:
        doc = yaml.safe_load(wf.text)
    except yaml.YAMLError as exc:
        result.findings.append(
            Finding(wf.path, "unparseable", "warning", f"Could not parse workflow YAML: {exc}")
        )
        return result
    if not isinstance(doc, dict):
        return result

    # PyYAML parses the bare key `on:` as boolean True.
    triggers = doc.get("on", doc.get(True))
    if isinstance(triggers, dict):
        trigger_names = set(triggers)
    elif isinstance(triggers, str):
        trigger_names = {triggers}
    elif isinstance(triggers, list):
        if not all(isinstance(t, str) for t in triggers):
            result.findings.append(
                Finding(wf.path, "unparseable", "warning", "Unsupported `on:` trigger list shape")
            )
            return result
        trigger_names = set(triggers)
    else:
        trigger_names = set()

    jobs = doc.get("jobs", {}) or {}
    if not isinstance(jobs, dict):
        result.findings.append(
            Finding(wf.path, "unparseable", "warning", "Unsupported `jobs:` shape (expected a mapping)")
        )
        return result

    if "pull_request_target" in trigger_names:
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            if _checks_out_pr_head(job):
                result.findings.append(
                    Finding(
                        wf.path,
                        "pull_request_target_checks_out_pr_code",
                        "critical",
                        f"Job '{job_name}' runs on `pull_request_target` (which has repo "
                        "secrets and write token) but checks out the untrusted PR head. "
                        "This lets a PR author run code with your secrets.",
                    )
                )
        # Auto-fix (flip to `pull_request`) only where a blind text substitution is provably safe.
        if (
            result.findings
            and not _file_relies_on_elevated_token(wf.text)
            and not _declares_write_permissions(doc)
            and "pull_request" not in trigger_names
            and wf.text.count("pull_request_target") == 1
        ):
            result.fixes[wf.path] = wf.text.replace("pull_request_target", "pull_request")

    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        for step in _steps(job):
            run = step.get("run")
            if not isinstance(run, str):
                continue  # a non-string `run:` is not a script GitHub would execute
            if any(
                expr in run
                for expr in (
                    "github.event.pull_request.title",
                    "github.event.pull_request.body",
                    "github.event.issue.title",
                    "github.event.issue.body",
                    "github.event.comment.body",
                    "github.head_ref",
                )
            ):
                result.findings.append(
                    Finding(
                        wf.path,
                        "untrusted_input_in_run",
                        "high",
                        f"Job '{job_name}' interpolates attacker-controlled text "
                        "(PR/issue title, body, or branch name) directly into a `run:` "
                        "shell script — a script-injection vector. Pass it via `env:` "
                        "and reference the environment variable instead.",
                    )
                )

    return result


def lint_all(client: GitHubClient, owner: str, repo: str) -> LintResult:
    combined = LintResult()
    for wf in fetch_workflows(client, owner, repo):
        r = lint(wf)
        combined.findings.extend(r.findings)
        combined.fixes.update(r.fixes)
    return combined


_PR_TITLE = "Harden GitHub Actions workflows (Clevis policy lint)"
_PR_BODY = (
    "Clevis's workflow policy lint flagged a `pull_request_target` workflow that checks "
    "out untrusted PR code. This changes the trigger to `pull_request`, which is the safe "
    "equivalent when the workflow does not use repository secrets.\n\nReview carefully "
    "before merging."
)


def _only_touches(
    client: GitHubClient, owner: str, repo: str, pr: dict, default_branch: str, branch: str, fixes: dict[str, str]
) -> bool:
    """Whether an open PR can carry the fix: it targets the default branch and changes only files this run
    rewrites in full, so what gets merged is exactly Clevis's content."""
    if (pr.get("base") or {}).get("ref") != default_branch:
        return False
    compare = client.request(
        "GET",
        f"/repos/{owner}/{repo}/compare/{quote_branch(default_branch, safe='/')}...{quote_branch(branch, safe='/')}",
    )
    files = compare.get("files") if isinstance(compare, dict) else None
    # GitHub lists at most 300 files here; a longer diff cannot be checked and is far from anything Clevis made.
    return files is not None and len(files) < 300 and all(f.get("filename") in fixes for f in files)


def open_fix_pr(client: GitHubClient, owner: str, repo: str, result: LintResult) -> str | None:
    """Commit each fixed file to a ``clevis/workflow-lint-fix`` branch and open a PR.
    Returns the PR html_url, or None when there's nothing to fix. Idempotent: if a fix
    PR from a previous run is still open, its files are refreshed and its URL returned
    rather than 422-ing or force-resetting the branch under the open PR. An open PR that changes anything else
    is not Clevis's (write access is enough to prepare one under this name): another branch name is used."""
    if not result.fixes:
        return None

    repo_meta = client.request("GET", f"/repos/{owner}/{repo}")
    default_branch = repo_meta["default_branch"]

    # Every open PR on a branch of this family, so a suffixed one opened by an earlier run is found again.
    ours = [
        pr
        for pr in client.request_paginated(f"/repos/{owner}/{repo}/pulls", params={"state": "open"})
        if (pr["head"]["ref"] == _FIX_BRANCH or pr["head"]["ref"].startswith(f"{_FIX_BRANCH}-"))
        and ((pr["head"].get("repo") or {}).get("full_name") or "").lower() == f"{owner}/{repo}".lower()
    ]
    existing_pr = next(
        (pr for pr in ours if _only_touches(client, owner, repo, pr, default_branch, pr["head"]["ref"], result.fixes)),
        None,
    )
    if existing_pr:
        branch = existing_pr["head"]["ref"]
    elif any(pr["head"]["ref"] == _FIX_BRANCH for pr in ours):
        branch = f"{_FIX_BRANCH}-{secrets.token_hex(4)}"
    else:
        branch = _FIX_BRANCH
    existing_pr_url = existing_pr["html_url"] if existing_pr else None

    if existing_pr_url is None:
        # No open PR — (re)create the branch at the current default-branch tip. A stale
        # branch left behind by a merged/closed PR is safe to reset here.
        base_sha = client.request(
            "GET", f"/repos/{owner}/{repo}/git/ref/heads/{quote_branch(default_branch, safe='/')}"
        )["object"]["sha"]
        try:
            client.request(
                "POST",
                f"/repos/{owner}/{repo}/git/refs",
                json={"ref": f"refs/heads/{branch}", "sha": base_sha},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise
            client.request(
                "PATCH",
                f"/repos/{owner}/{repo}/git/refs/heads/{branch}",
                json={"sha": base_sha, "force": True},
            )

    for path, fixed_text in result.fixes.items():
        try:
            existing = client.request(
                "GET", f"/repos/{owner}/{repo}/contents/{quote_path(path)}", params={"ref": branch}
            )
            existing_sha = existing["sha"]
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            existing_sha = None  # file absent on the branch — PUT without a sha creates it
        body = {
            "message": f"ci: harden {path} against pull_request_target misuse",
            "content": base64.b64encode(fixed_text.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if existing_sha is not None:
            body["sha"] = existing_sha
        client.request("PUT", f"/repos/{owner}/{repo}/contents/{quote_path(path)}", json=body)

    if existing_pr_url is not None:
        return existing_pr_url

    pr = client.request(
        "POST",
        f"/repos/{owner}/{repo}/pulls",
        json={"title": _PR_TITLE, "head": branch, "base": default_branch, "body": _PR_BODY},
    )
    return pr["html_url"]
