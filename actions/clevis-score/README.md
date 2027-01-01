# Clevis score gate

Fail a workflow when your organization's Clevis security score drops below a threshold, when specific checks are failing, when the scan is too old, or when an open alert is past its remediation deadline.

```yaml
jobs:
  security-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: nazarli-shabnam/clevis/actions/clevis-score@main   # pin a tag or SHA in real use
        with:
          api-url: https://clevis.example.com
          org: acme
          token: ${{ secrets.CLEVIS_API_TOKEN }}
          threshold: 80
          fail-on-checks: repository_default_branch_protection_enabled,repository_secret_scanning_enabled
          fail-on-sla-breach: "true"   # optional, off by default
          max-scan-age: 604800   # optional, in seconds (7 days here); fails on an older stored scan
          refresh: "false"   # "true" runs a fresh scan first (uses the org's GitHub App/token)
```

## Using the org's target score

Set `threshold: target` to gate on the target score an org admin set in Clevis (Settings → the org), so workflows don't
keep their own copy. If no target is set, or the API is too old to report one, the action exits 2.

## Getting a token

An org admin creates one under **Settings → the org → API tokens** (or with `POST /orgs/{org}/api-tokens`); the plaintext is shown once. Tokens
cannot change configuration, are bound to a single org, revocable (`DELETE /orgs/{org}/api-tokens/{id}`), and every create/revoke is
audit-logged. Pass `expires_in_days` (1-3650) to create a token that expires on its own; omit it for one that
lasts until revoked. Scans a token triggers are audit-logged under `api_token:<id>`. A token can read the latest score (`GET /api/v1/orgs/{org}/score`) and trigger a fresh scan
(`POST /api/v1/orgs/{org}/scan`). A scan stores a score snapshot (it feeds the badge and trend history) and can send
score-drop alerts. Scans run one at a time per org, and if one finished within the last minute that result is returned
instead of scanning again, so `refresh: "true"` in a tight loop doesn't burn the org's GitHub rate limit.

## First run and errors

The action also sets `reused` (`true` when the evaluated scan was already stored rather than run for this request) and
`scan-age-seconds` outputs, so a gate can tell a fresh scan from a reused one.

With `refresh: "false"` the gate reads the latest stored scan, however old it is. Set `max-scan-age` (seconds) to fail the
job when that scan is older. If the response has no scan age, the gate fails too. Empty or unset means no limit.

A new org has no stored score yet: the first run needs `refresh: "true"` (or an existing scan), otherwise the API answers
`404 No scan yet`. When the API rejects a request the action prints its reason after the status, for example
`HTTP 401: Invalid or revoked API token` (an expired token reads the same), `HTTP 404: Organization not found`,
or `HTTP 400` with the no-installation message for `refresh: "true"`.

## Alert deadlines

Set `fail-on-sla-breach: "true"` to check open Dependabot and code scanning alerts, even when the
score passes. The action uses the same token to read `GET /api/v1/orgs/{org}/alerts/summary` with
the `read` scope. When the input is off, the action makes no extra request.

For each kind, the API returns counts by severity. For example, `kinds.dependabot.severities.critical`
might contain `{"open": 3, "breaches": 1, "sla_days": 7}`. One of the three open alerts is older
than seven days, so the action exits with code 1. Each kind uses its own burn-down settings.
A severity with no deadline has `sla_days: null` and no breaches.

A kind has `synced: true` only when every repository known from alert sync records or open alerts
has a complete listing for that kind within the last 30 days. This covers stored inventory only.
Clevis cannot infer repositories it has never seen. A missing or expired listing, including a stale
record for a removed repository, makes the kind's `severities` null and the action exits with code 2.
After a verified rename within the same owner, the gate requires fresh listings under the new name.
On an organization login change, Clevis expires the listings and moves unambiguous keys to the new owner.
An ambiguous move or an open alert still under the old name keeps that name in scope.
A suspended GitHub App makes both kinds unavailable even if the last listings are recent.
Check the alert backfill and GitHub App permissions. Setting `refresh` runs a score scan only.

## Waived checks

Each entry in the score response's `checks` array carries `waived` (the check has an active waiver) and `scored` (it counted
toward `score`, `total_checks` and `failed_checks`; `false` for waived and informational checks). A waived check keeps its real
`status` (`fail`), so a custom gate should skip entries with `waived: true`, as `fail-on-checks` here does.

## Exit codes

With the alert gate enabled, an overdue alert also returns 1. An invalid input or unavailable
alert assessment returns 2, even if the score fails. The action still prints the score, writes
the score outputs and reports failures from any fully synced kind when the other is missing.

| Code | Meaning |
|------|---------|
| 0 | Gate passed |
| 1 | Score below the threshold, or a named check is failing/errored/missing, or the scan is older than `max-scan-age` (or has no age while it is set) |
| 2 | Could not obtain a score (bad config such as a `threshold` outside 0-100, `threshold: target` with no target score set, or a `refresh` that is not `true` or `false`, HTTP error, unreachable API, connection/TLS error, unreadable response, or no scored checks yet: the API returns a `null` score when nothing was assessed, for example an org with no repositories) |

The script uses only the Python standard library, so it also works as a plain CLI:
`CLEVIS_API_URL=... CLEVIS_ORG=acme CLEVIS_TOKEN=... CLEVIS_THRESHOLD=80 python3 check.py`.

## Score badge

Opt in per org with `PUT /orgs/{org}/badge` (`{"enabled": true}`), then embed
`https://<your-clevis>/badges/<org>/score.svg`. The badge shows only the bare score. An enabled but never-scanned org
shows a grey "unknown" badge; disabled and unknown orgs return 404.
