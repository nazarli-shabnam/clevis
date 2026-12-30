"""Workflow listing/run-history/dispatch endpoints.

Reads accept an optional PAT via the `X-GitHub-Token` header; dispatch is a POST with
the token in the body and requires org-admin (no dry-run mode exists for dispatch).
"""

import base64
import logging
from datetime import datetime

import httpx
import yaml
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.orm import Session

from src.core.path_params import Owner, Repo
from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.rbac import OrgContext, assert_owner_matches_org, audit_write_tenant, require_org_role
from src.repositories import audit_repo
from src.schemas.automation import (
    DispatchAllInput,
    DispatchAllResponse,
    DispatchAllResult,
    DispatchInput,
    DispatchResponse,
    RunSummary,
    RunsResponse,
    WorkflowInputField,
    WorkflowInputsResponse,
    WorkflowSummary,
    WorkflowsResponse,
)
from src.services import notifications
from src.services.github_client import GitHubClient, github_error as _github_error
from src.services.github_paths import quote_path
from src.services.token_resolution import (
    InsufficientOrgRole,
    NoGitHubTokenAvailable,
    resolve_org_token,
    resolve_owner_token,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _run_duration_ms(run: dict) -> int | None:
    started = run.get("run_started_at")
    updated = run.get("updated_at")
    if not started or not updated or run.get("status") != "completed":
        return None
    try:
        start_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
    except ValueError:
        return None
    delta_ms = int((end_dt - start_dt).total_seconds() * 1000)
    return delta_ms if delta_ms >= 0 else None


def _list_workflows(owner: str, repo: str, token: str) -> WorkflowsResponse:
    client = GitHubClient(token)
    try:
        data = client.request("GET", f"/repos/{owner}/{repo}/actions/workflows")
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc

    workflows = [
        WorkflowSummary(id=w["id"], name=w["name"], path=w["path"], state=w["state"])
        for w in data.get("workflows", [])
    ]

    # Best-effort overlay of each workflow's most recent run -- a failure here shouldn't
    # fail the whole response since the workflow list already succeeded.
    try:
        runs_data = client.request("GET", f"/repos/{owner}/{repo}/actions/runs", params={"per_page": 100})
        latest_by_workflow: dict[int, dict] = {}
        for run in runs_data.get("workflow_runs", []):
            wf_id = run.get("workflow_id")
            if wf_id is not None and wf_id not in latest_by_workflow:
                latest_by_workflow[wf_id] = run
        for wf in workflows:
            latest = latest_by_workflow.get(wf.id)
            if latest:
                wf.last_run_status = latest.get("status")
                wf.last_run_conclusion = latest.get("conclusion")
                wf.last_run_at = latest.get("created_at")
    except (httpx.HTTPStatusError, httpx.RequestError):
        pass

    return WorkflowsResponse(repository=f"{owner}/{repo}", workflows=workflows)


def _list_runs(owner: str, repo: str, token: str, per_page: int) -> RunsResponse:
    client = GitHubClient(token)
    try:
        data = client.request("GET", f"/repos/{owner}/{repo}/actions/runs", params={"per_page": per_page})
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc

    runs = [
        RunSummary(
            id=r["id"],
            name=r.get("name"),
            status=r["status"],
            conclusion=r.get("conclusion"),
            head_branch=r.get("head_branch", ""),
            created_at=r["created_at"],
            duration_ms=_run_duration_ms(r),
            html_url=r.get("html_url"),
        )
        for r in data.get("workflow_runs", [])
    ]
    return RunsResponse(repository=f"{owner}/{repo}", runs=runs)


def _alert_failures(
    db: Session, tenant_id: int | None, owner: str, repo: str, actor: str, failures: list[dict]
) -> None:
    """Tell alert destinations a dispatch GitHub rejected. Best-effort: the caller's response is unaffected."""
    if tenant_id is None or not failures:
        return
    try:
        notifications.notify_automation_failed(db, tenant_id, owner, repo, failures, actor=actor)
    except Exception:
        logger.exception("automation failure alert failed for %s/%s", owner, repo)


def _dispatch(
    db: Session,
    owner: str,
    repo: str,
    workflow_id: int,
    payload: DispatchInput,
    token: str,
    actor: str,
    tenant_id: int | None = None,
) -> DispatchResponse:
    target = f"{owner}/{repo}#{workflow_id}"
    audit_repo.write(
        db,
        actor,
        "automation.workflow.dispatch",
        target,
        # Input names only: values can carry secrets (a token passed to the workflow), and the audit log is
        # readable by every org admin and kept for months.
        {"ref": payload.ref, "input_keys": sorted(payload.inputs or {})},
        tenant_id=tenant_id,
    )
    client = GitHubClient(token)
    try:
        client.request(
            "POST",
            f"/repos/{owner}/{repo}/actions/workflows/{workflow_id}/dispatches",
            json={"ref": payload.ref, "inputs": payload.inputs or {}},
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        err = _github_error(exc)
        _alert_failures(db, tenant_id, owner, repo, actor, [{"workflow": f"#{workflow_id}", "message": str(err.detail)}])
        raise err from exc
    return DispatchResponse(dispatched=True, message="Workflow dispatched.")


# Bounds one bulk-dispatch request to sequential GitHub POSTs; more workflows than this
# should dispatch individually.
_BULK_DISPATCH_MAX = 40


def _github_message(exc: httpx.HTTPStatusError) -> str:
    try:
        return exc.response.json().get("message") or ""
    except (ValueError, AttributeError):
        return ""


def _list_all_workflows(client: GitHubClient, owner: str, repo: str) -> list[dict]:
    """Every workflow across every page. GitHub's `/actions/workflows` returns a
    ``{total_count, workflows}`` object (not a bare array), so request_paginated's
    Link-following can't be reused -- page through it explicitly instead."""
    workflows: list[dict] = []
    page = 1
    while True:
        data = client.request(
            "GET",
            f"/repos/{owner}/{repo}/actions/workflows",
            params={"per_page": 100, "page": page},
        )
        batch = data.get("workflows", [])
        workflows.extend(batch)
        total = data.get("total_count")
        # Stop on an empty/short page or once total_count is reached (guards infinite loop).
        if not batch or len(batch) < 100 or (total is not None and len(workflows) >= total):
            break
        page += 1
    return workflows


class _WorkflowLoader(yaml.SafeLoader):
    """Use YAML 1.2 boolean spelling without changing PyYAML's global resolvers."""

    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        # Otherwise distinct input names such as on and yes collapse to the same key.
        if tag == "tag:yaml.org,2002:bool" and value.lower() not in ("true", "false"):
            return self.DEFAULT_SCALAR_TAG
        return tag


def _dispatch_skip_reason(client: GitHubClient, owner: str, repo: str, path: str, ref: str) -> str | None:
    """Why this workflow cannot run with the empty inputs sent by bulk dispatch."""
    blob = client.request("GET", f"/repos/{owner}/{repo}/contents/{quote_path(path)}", params={"ref": ref})
    if not isinstance(blob, dict):  # a directory on this ref comes back as a list
        raise ValueError("workflow file could not be read")
    # The Contents API can return metadata without the file bytes. Only a
    # genuinely empty file is evidence that there is no dispatch trigger.
    content = blob.get("content")
    if blob.get("encoding") == "none" or not isinstance(content, str) or (not content and blob.get("size") != 0):
        raise ValueError("workflow file could not be read")
    try:
        doc = yaml.load(base64.b64decode(content).decode("utf-8"), Loader=_WorkflowLoader)
    except Exception as exc:
        # PyYAML constructors can raise non-YAMLError exceptions (e.g. KeyError for !!bool foo).
        # Keep unreadable files local to this workflow, even after other dispatches have started.
        raise ValueError("workflow file could not be read") from exc
    triggers = doc.get("on") if isinstance(doc, dict) else None
    if triggers == "workflow_dispatch" or isinstance(triggers, list) and "workflow_dispatch" in triggers:
        return None
    if not isinstance(triggers, dict) or "workflow_dispatch" not in triggers:
        return "No workflow_dispatch trigger"

    dispatch = triggers["workflow_dispatch"]
    inputs = dispatch.get("inputs") if isinstance(dispatch, dict) else None
    if not isinstance(inputs, dict):
        return None
    # False and zero are valid defaults for boolean and number inputs.
    missing = [
        str(name) for name, spec in inputs.items()
        if isinstance(spec, dict) and spec.get("required") is True and spec.get("default") is None
    ]
    return f"Needs inputs: {', '.join(missing)}" if missing else None


def _read_workflow_doc(client: GitHubClient, owner: str, repo: str, path: str, ref: str) -> dict:
    """The workflow file at ``path`` on ``ref``, parsed. Raises ``ValueError`` on a file that cannot be read, so
    callers report that workflow as failed rather than guessing; httpx errors propagate."""
    blob = client.request("GET", f"/repos/{owner}/{repo}/contents/{quote_path(path)}", params={"ref": ref})
    if not isinstance(blob, dict):  # a directory on this ref comes back as a list
        raise ValueError("workflow file could not be read")
    content = blob.get("content")
    if blob.get("encoding") == "none" or not isinstance(content, str) or (not content and blob.get("size") != 0):
        raise ValueError("workflow file could not be read")
    try:
        doc = yaml.load(base64.b64decode(content).decode("utf-8"), Loader=_WorkflowLoader)
    except Exception as exc:
        # PyYAML constructors can raise non-YAMLError exceptions (e.g. KeyError for !!bool foo).
        raise ValueError("workflow file could not be read") from exc
    if not isinstance(doc, dict):
        raise ValueError("workflow file could not be read")
    return doc


def _input_default(value: object) -> str:
    """A dispatch sends strings, so a boolean default becomes "true"/"false"."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _dispatch_input_fields(doc: dict) -> list[WorkflowInputField] | None:
    """`on.workflow_dispatch.inputs` as form fields, or None when the workflow has no dispatch trigger."""
    triggers = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on:` key as the boolean True
    if not isinstance(triggers, dict):
        # `on: workflow_dispatch` or `on: [push, workflow_dispatch]`: dispatchable, with nothing to fill in.
        declared = triggers if isinstance(triggers, list) else [triggers]
        return [] if "workflow_dispatch" in declared else None
    if "workflow_dispatch" not in triggers:
        return None
    # `on: {workflow_dispatch:}` (a bare trigger with no inputs) is dispatchable with nothing to fill in.
    dispatch = triggers["workflow_dispatch"]
    inputs = dispatch.get("inputs") if isinstance(dispatch, dict) else None
    if not isinstance(inputs, dict):
        return []
    fields: list[WorkflowInputField] = []
    for name, spec in inputs.items():
        spec = spec if isinstance(spec, dict) else {}
        default = spec.get("default")
        # A malformed `options:` (a scalar instead of a list) must not fail the whole endpoint: the field just
        # offers no choices, like a choice input GitHub itself would refuse.
        options = spec.get("options")
        fields.append(
            WorkflowInputField(
                name=str(name),
                description=str(spec.get("description") or ""),
                type=str(spec.get("type") or "string"),
                required=bool(spec.get("required")),
                default=None if default is None else _input_default(default),
                options=[str(o) for o in options] if isinstance(options, list) else [],
            )
        )
    return fields


def _workflow_inputs(owner: str, repo: str, workflow_id: int, ref: str, token: str) -> WorkflowInputsResponse:
    """The workflow's dispatch inputs at ``ref``. A file that cannot be read is a 200 with a note and no inputs, so
    the caller dispatches the way it did before this endpoint existed."""
    client = GitHubClient(token)
    try:
        workflow = client.request("GET", f"/repos/{owner}/{repo}/actions/workflows/{workflow_id}")
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc
    path = workflow.get("path") if isinstance(workflow, dict) else None
    base = {"repository": f"{owner}/{repo}", "workflow_id": workflow_id, "ref": ref}
    if not isinstance(path, str) or not path:
        return WorkflowInputsResponse(
            **base, inputs=[], note="GitHub did not say where this workflow's file is, so its inputs are not shown."
        )
    try:
        doc = _read_workflow_doc(client, owner, repo, path, ref)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise _github_error(exc) from exc
        return WorkflowInputsResponse(
            **base, inputs=[], note="The workflow file could not be read at this ref, so its inputs are not shown."
        )
    except httpx.RequestError as exc:
        raise _github_error(exc) from exc
    except ValueError:
        return WorkflowInputsResponse(
            **base, inputs=[], note="The workflow file could not be read, so its inputs are not shown."
        )
    fields = _dispatch_input_fields(doc)
    if fields is None:
        return WorkflowInputsResponse(**base, inputs=[], note="This workflow has no workflow_dispatch trigger.")
    return WorkflowInputsResponse(**base, inputs=fields)


def _preview_dispatch_all(
    db: Session, owner: str, repo: str, payload: DispatchAllInput, active: list[dict], client: GitHubClient,
    actor: str, tenant_id: int | None,
) -> DispatchAllResponse:
    """Dry run: nothing is dispatched. One audit row records who looked and what would have run."""
    results: list[DispatchAllResult] = []
    for w in active:
        wf_id, name = w["id"], w["name"]
        try:
            reason = _dispatch_skip_reason(client, owner, repo, w.get("path", ""), payload.ref)
            if reason:
                results.append(DispatchAllResult(workflow_id=wf_id, name=name, status="skipped", message=reason))
            else:
                results.append(DispatchAllResult(workflow_id=wf_id, name=name, status="would_dispatch"))
        except httpx.HTTPStatusError as exc:
            message = _github_message(exc) or f"GitHub API error: {exc.response.status_code}"
            results.append(DispatchAllResult(workflow_id=wf_id, name=name, status="failed", message=message))
        except httpx.RequestError:
            results.append(DispatchAllResult(workflow_id=wf_id, name=name, status="failed", message="GitHub API unreachable"))
        except ValueError as exc:
            results.append(DispatchAllResult(workflow_id=wf_id, name=name, status="failed", message=str(exc)))
    audit_repo.write(
        db, actor, "automation.workflow.dispatch_dryrun", f"{owner}/{repo}",
        {"ref": payload.ref, "would_dispatch": [r.workflow_id for r in results if r.status == "would_dispatch"]},
        tenant_id=tenant_id,
    )
    return DispatchAllResponse(
        ref=payload.ref,
        results=results,
        dispatched_count=0,
        skipped_count=sum(r.status == "skipped" for r in results),
        failed_count=sum(r.status == "failed" for r in results),
        dry_run=True,
        would_dispatch_count=sum(r.status == "would_dispatch" for r in results),
    )


def _dispatch_all(
    db: Session,
    owner: str,
    repo: str,
    payload: DispatchAllInput,
    token: str,
    actor: str,
    tenant_id: int | None = None,
) -> DispatchAllResponse:
    client = GitHubClient(token)
    try:
        all_workflows = _list_all_workflows(client, owner, repo)
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc

    active = [w for w in all_workflows if w.get("state") == "active"]
    if len(active) > _BULK_DISPATCH_MAX:
        raise HTTPException(
            status_code=422,
            detail=f"Too many workflows for bulk dispatch ({_BULK_DISPATCH_MAX} max); dispatch individually.",
        )

    if payload.dry_run:
        return _preview_dispatch_all(db, owner, repo, payload, active, client, actor, tenant_id)

    results: list[DispatchAllResult] = []
    for w in active:
        wf_id, name = w["id"], w["name"]
        try:
            reason = _dispatch_skip_reason(client, owner, repo, w.get("path", ""), payload.ref)
        except (httpx.HTTPError, ValueError):
            # A token with Actions write access may lack Contents read access.
            # Preserve dispatch in that case and let GitHub validate the request.
            reason = None
        if reason:
            results.append(DispatchAllResult(workflow_id=wf_id, name=name, status="skipped", message=reason))
            continue

        # One audit row per attempted workflow, written before the call, so a rejected
        # dispatch still leaves a record.
        audit_repo.write(
            db,
            actor,
            "automation.workflow.dispatch",
            f"{owner}/{repo}#{wf_id}",
            {"ref": payload.ref, "inputs": {}, "bulk": True},
            tenant_id=tenant_id,
        )
        try:
            client.request(
                "POST",
                f"/repos/{owner}/{repo}/actions/workflows/{wf_id}/dispatches",
                json={"ref": payload.ref, "inputs": {}},
            )
        except httpx.HTTPStatusError as exc:
            message = _github_message(exc)
            if exc.response.status_code == 422 and "workflow_dispatch" in message:
                results.append(
                    DispatchAllResult(
                        workflow_id=wf_id, name=name, status="skipped",
                        message="No workflow_dispatch trigger",
                    )
                )
            else:
                results.append(
                    DispatchAllResult(
                        workflow_id=wf_id, name=name, status="failed",
                        message=message or f"GitHub API error: {exc.response.status_code}",
                    )
                )
        except httpx.RequestError:
            results.append(
                DispatchAllResult(
                    workflow_id=wf_id, name=name, status="failed",
                    message="GitHub API unreachable",
                )
            )
        else:
            results.append(DispatchAllResult(workflow_id=wf_id, name=name, status="dispatched"))

    _alert_failures(
        db, tenant_id, owner, repo, actor,
        [{"workflow": r.name, "message": r.message} for r in results if r.status == "failed"],
    )
    return DispatchAllResponse(
        ref=payload.ref,
        results=results,
        dispatched_count=sum(r.status == "dispatched" for r in results),
        skipped_count=sum(r.status == "skipped" for r in results),
        failed_count=sum(r.status == "failed" for r in results),
    )


@router.get("/orgs/{org_login}/repos/{owner}/{repo}/workflows", response_model=WorkflowsResponse)
def org_list_workflows(
    org_login: str,
    owner: Owner,
    repo: Repo,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    assert_owner_matches_org(owner, ctx)
    try:
        token = resolve_org_token(db, org_id=ctx.org.id, account_login=owner, client_token=x_github_token)
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _list_workflows(owner, repo, token)


@router.get("/orgs/{org_login}/repos/{owner}/{repo}/actions/runs", response_model=RunsResponse)
def org_list_runs(
    org_login: str,
    owner: Owner,
    repo: Repo,
    per_page: int = Query(default=10, ge=1, le=100),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    assert_owner_matches_org(owner, ctx)
    try:
        token = resolve_org_token(db, org_id=ctx.org.id, account_login=owner, client_token=x_github_token)
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _list_runs(owner, repo, token, per_page)


@router.post("/orgs/{org_login}/repos/{owner}/{repo}/workflows/{workflow_id}/dispatch", response_model=DispatchResponse)
def org_dispatch_workflow(
    org_login: str,
    owner: Owner,
    repo: Repo,
    workflow_id: int,
    payload: DispatchInput,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    assert_owner_matches_org(owner, ctx)
    client_token = payload.token.get_secret_value() if payload.token else None
    try:
        token = resolve_org_token(db, org_id=ctx.org.id, account_login=owner, client_token=client_token)
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _dispatch(db, owner, repo, workflow_id, payload, token, actor=user.email, tenant_id=ctx.org.tenant_id)


@router.post("/orgs/{org_login}/repos/{owner}/{repo}/workflows/dispatch-all", response_model=DispatchAllResponse)
def org_dispatch_all_workflows(
    org_login: str,
    owner: Owner,
    repo: Repo,
    payload: DispatchAllInput,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    assert_owner_matches_org(owner, ctx)
    client_token = payload.token.get_secret_value() if payload.token else None
    try:
        token = resolve_org_token(db, org_id=ctx.org.id, account_login=owner, client_token=client_token)
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _dispatch_all(db, owner, repo, payload, token, actor=user.email, tenant_id=ctx.org.tenant_id)


@router.get("/me/repos/{owner}/{repo}/workflows", response_model=WorkflowsResponse)
def personal_list_workflows(
    owner: Owner,
    repo: Repo,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    try:
        token = resolve_owner_token(db, user_id=user.id, owner=owner, client_token=x_github_token)
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _list_workflows(owner, repo, token)


@router.get("/me/repos/{owner}/{repo}/actions/runs", response_model=RunsResponse)
def personal_list_runs(
    owner: Owner,
    repo: Repo,
    per_page: int = Query(default=10, ge=1, le=100),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    try:
        token = resolve_owner_token(db, user_id=user.id, owner=owner, client_token=x_github_token)
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _list_runs(owner, repo, token, per_page)


@router.get("/me/repos/{owner}/{repo}/workflows/{workflow_id}/inputs", response_model=WorkflowInputsResponse)
def personal_workflow_inputs(
    owner: Owner,
    repo: Repo,
    workflow_id: int,
    ref: str = Query(..., min_length=1, max_length=255),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    """What a dispatch of this workflow has to fill in, for the dispatch form. Read-only."""
    try:
        token = resolve_owner_token(db, user_id=user.id, owner=owner, client_token=x_github_token)
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _workflow_inputs(owner, repo, workflow_id, ref, token)


@router.post("/me/repos/{owner}/{repo}/workflows/{workflow_id}/dispatch", response_model=DispatchResponse)
def personal_dispatch_workflow(
    owner: Owner,
    repo: Repo,
    workflow_id: int,
    payload: DispatchInput,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    client_token = payload.token.get_secret_value() if payload.token else None
    try:
        token = resolve_owner_token(db, user_id=user.id, owner=owner, client_token=client_token, min_role="admin")
    except InsufficientOrgRole as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _dispatch(db, owner, repo, workflow_id, payload, token, actor=user.email, tenant_id=audit_write_tenant(db, user.id, owner))


@router.post("/me/repos/{owner}/{repo}/workflows/dispatch-all", response_model=DispatchAllResponse)
def personal_dispatch_all_workflows(
    owner: Owner,
    repo: Repo,
    payload: DispatchAllInput,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    client_token = payload.token.get_secret_value() if payload.token else None
    try:
        token = resolve_owner_token(db, user_id=user.id, owner=owner, client_token=client_token, min_role="admin")
    except InsufficientOrgRole as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _dispatch_all(db, owner, repo, payload, token, actor=user.email, tenant_id=audit_write_tenant(db, user.id, owner))
