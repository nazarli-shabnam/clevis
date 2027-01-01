#!/usr/bin/env python3
"""Fail a CI job when an org's Clevis score is below a threshold, a named check fails, the scan is too old or an alert is overdue.

Standard library only, so the action needs no install step. Configuration comes from the
environment (set by action.yml); the API token is read from CLEVIS_TOKEN and is never printed.

Exit codes: 0 = gate passed, 1 = gate failed, 2 = invalid configuration or unavailable data.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator

_FAILING = {"fail", "error"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib re-sends custom headers (our bearer token) to wherever a redirect points, so never follow one."""

    def redirect_request(self, *args, **kwargs):
        return None


def check_api_url(api_url: str) -> None:
    """The bearer token must only ever travel over https (plain http only for a local dev server)."""
    parts = urllib.parse.urlsplit(api_url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS:
        return
    raise ValueError("api-url must be an https URL")


def evaluate(data: dict, threshold: int, required_checks: list[str], max_scan_age: int | None = None) -> list[str]:
    """Return human-readable gate failures (empty list = pass)."""
    problems: list[str] = []
    score = data.get("score")
    if not isinstance(score, int):
        return ["response did not contain a numeric score"]
    if score < threshold:
        problems.append(f"score {score} is below the threshold {threshold}")
    if max_scan_age is not None:
        age = data.get("scan_age_seconds")
        if not isinstance(age, int):  # an unknown age must not pass a gate that asks for a fresh scan
            problems.append(f"the response has no scan age, so max-scan-age ({max_scan_age} s) cannot be checked")
        elif age > max_scan_age:
            problems.append(f"the scan is {age} s old, more than max-scan-age ({max_scan_age} s)")
    checks = data.get("checks")
    by_id = {c.get("id"): c for c in (checks if isinstance(checks, list) else []) if isinstance(c, dict)}
    for check_id in required_checks:
        check = by_id.get(check_id)
        if check is None:
            problems.append(f"required check '{check_id}' was not found in the scan")
        elif check.get("waived"):
            continue  # waived checks are excluded from the score; the gate must agree with it
        elif check.get("status") in _FAILING:
            problems.append(f"check '{check_id}' ({check.get('title', '')}) is {check['status']}")
    return problems


def _workflow_command_text(text: str) -> str:
    """One line only: a newline in a value echoed after `::error::` would let it start a new workflow command."""
    return " ".join(str(text).splitlines())


def _error_detail(exc: urllib.error.HTTPError) -> str:
    """The API's ``detail`` (e.g. "No scan yet; run one with POST ...") as ": <text>", or "" if there is none.
    Size-capped and collapsed to one line; it is server text, never the token."""
    try:
        detail = json.loads(exc.read(2048).decode("utf-8", "replace")).get("detail")
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return ""
    if not isinstance(detail, str) or not detail.strip():
        return ""
    return f": {_workflow_command_text(detail)[:300]}"


def _request(method: str, url: str, token: str) -> dict:
    req = urllib.request.Request(
        url,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "clevis-score-action"},
    )
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=120) as resp:  # scans can take a while
        data = json.loads(resp.read().decode())
    if not isinstance(data, dict):
        raise ValueError("response was not a JSON object")
    return data


def _org_url(api_url: str, org: str) -> str:
    return f"{api_url.rstrip('/')}/api/v1/orgs/{urllib.parse.quote(org, safe='')}"


def fetch_score(api_url: str, org: str, token: str, refresh: bool) -> dict:
    base = _org_url(api_url, org)
    return _request("POST", f"{base}/scan", token) if refresh else _request("GET", f"{base}/score", token)


def _sla_failures(summary: dict, org: str) -> Iterator[str]:
    """Unknown coverage is an unavailable gate (exit 2), never a clean bill of health."""
    kinds = summary.get("kinds")
    owner = summary.get("org")
    if not isinstance(kinds, dict) or not isinstance(owner, str) or owner.lower() != org.lower():
        raise ValueError("missing or mismatched organization in the alert summary")
    missing = []
    for kind in ("dependabot", "code_scanning"):
        entry = kinds.get(kind)
        if not isinstance(entry, dict) or entry.get("synced") is not True:
            missing.append(kind)
            continue
        counts = entry.get("severities")
        for severity in ("critical", "high", "medium", "low"):
            row = counts.get(severity) if isinstance(counts, dict) else None
            if not isinstance(row, dict):
                raise ValueError(f"missing {kind} {severity} alert counts")
            total, breaches = row.get("open"), row.get("breaches")
            if type(total) is not int or type(breaches) is not int or not 0 <= breaches <= total:
                raise ValueError(f"invalid {kind} {severity} alert counts")
            if breaches:
                yield f"{kind} ({severity}): {breaches} of {total} open alerts past SLA"
    if missing:
        raise ValueError(f"{', '.join(missing)} alerts are not fully synced. Check the latest alert backfill.")


def main(env: dict[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    api_url, org, token = env.get("CLEVIS_API_URL", ""), env.get("CLEVIS_ORG", ""), env.get("CLEVIS_TOKEN", "")
    if not (api_url and org and token):
        print("CLEVIS_API_URL, CLEVIS_ORG and CLEVIS_TOKEN are required", file=sys.stderr)
        return 2
    # "target" means the org's own target score, which only the API knows: resolved after the fetch.
    use_target = (env.get("CLEVIS_THRESHOLD") or "").strip().lower() == "target"
    try:
        threshold = 0 if use_target else int(env.get("CLEVIS_THRESHOLD") or 0)
    except ValueError:
        print('threshold must be an integer or "target"', file=sys.stderr)
        return 2
    if not 0 <= threshold <= 100:
        print("threshold must be from 0 to 100", file=sys.stderr)
        return 2
    sla = (env.get("CLEVIS_FAIL_ON_SLA_BREACH") or "").strip().lower()
    if sla not in ("", "true", "false"):
        print('fail-on-sla-breach must be "true" or "false"', file=sys.stderr)
        return 2
    refresh = (env.get("CLEVIS_REFRESH") or "").strip().lower()
    if refresh not in ("", "true", "false"):
        # A typo must not quietly gate on an old stored scan.
        print('refresh must be "true" or "false"', file=sys.stderr)
        return 2
    try:
        max_scan_age = int(env["CLEVIS_MAX_SCAN_AGE"]) if env.get("CLEVIS_MAX_SCAN_AGE") else None
    except ValueError:
        print("max-scan-age must be an integer", file=sys.stderr)
        return 2
    try:
        check_api_url(api_url)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    required = [c.strip() for c in (env.get("CLEVIS_FAIL_ON_CHECKS") or "").split(",") if c.strip()]

    try:
        data = fetch_score(api_url, org, token, refresh == "true")
    except urllib.error.HTTPError as exc:
        print(f"Clevis API returned HTTP {exc.code}{_error_detail(exc)}", file=sys.stderr)
        return 2
    # OSError covers URLError, TimeoutError and the connection/SSL errors raised while reading the body
    # (ConnectionResetError, ssl.SSLError); HTTPException covers IncompleteRead and friends. All of them
    # mean "could not get a score" (exit 2), never the traceback-exit-1 that reads as a failed gate.
    except (OSError, http.client.HTTPException) as exc:
        print(f"Could not reach the Clevis API: {type(exc).__name__}", file=sys.stderr)
        return 2
    except ValueError as exc:  # bad JSON / not an object: the API answered, but not with a score
        print(f"The Clevis API returned an unreadable response: {type(exc).__name__}", file=sys.stderr)
        return 2

    if "score" in data and data["score"] is None:
        # Not a gate failure: nothing was assessed (e.g. an org with no repositories), so there is no score to gate on.
        print(f"Clevis has no score for {_workflow_command_text(org)}: no scored checks yet", file=sys.stderr)
        return 2

    if use_target:
        threshold = data.get("target_score")
        if not isinstance(threshold, int):  # an unset target must not turn into a gate that passes everything
            print(f'threshold is "target" but {_workflow_command_text(org)} has no target score set in Clevis', file=sys.stderr)
            return 2

    problems = evaluate(data, threshold, required, max_scan_age)
    print(f"Clevis score for {_workflow_command_text(org)}: {_workflow_command_text(data.get('score'))} (threshold {threshold})")
    out = env.get("GITHUB_OUTPUT")
    if out and isinstance(data.get("score"), int):
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"score={data['score']}\n")
            if isinstance(data.get("reused"), bool):
                fh.write(f"reused={str(data['reused']).lower()}\n")
            if isinstance(data.get("scan_age_seconds"), int):
                fh.write(f"scan-age-seconds={data['scan_age_seconds']}\n")
    for problem in problems:
        print(f"::error::Clevis gate failed: {_workflow_command_text(problem)}")
    # A missing alert listing must not suppress a valid score or any known failures.
    if sla == "true":
        try:
            summary = _request("GET", f"{_org_url(api_url, org)}/alerts/summary", token)
            for failure in _sla_failures(summary, org):
                print(f"::error::Clevis gate failed: {failure}")
                problems.append(failure)
        except urllib.error.HTTPError as exc:
            print(f"Clevis API returned HTTP {exc.code}{_error_detail(exc)}", file=sys.stderr)
            return 2
        except (OSError, http.client.HTTPException, ValueError) as exc:
            detail = str(exc) if type(exc) is ValueError else type(exc).__name__
            print(f"Cannot evaluate alert SLA: {_workflow_command_text(detail)}", file=sys.stderr)
            return 2
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
