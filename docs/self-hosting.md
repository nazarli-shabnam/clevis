# Self-hosting

This is the infrastructure/ops guide — getting the Clevis stack itself running and configured. For how to sign in and connect a GitHub org once the instance is up, see the [README](../README.md#get-started).

## Requirements

- Docker + Docker Compose

## Setup

1. Clone the repo and copy the env template:

   ```bash
   git clone https://github.com/nazarli-shabnam/clevis
   cd clevis
   cp .env.example .env
   ```

2. Fill in `.env`. Four vars are hard-required (the API fails to start without them) — `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `REDIS_PASSWORD` (`openssl rand -hex 32` — auths the `redis` service used for webhook ingestion, issue #191). Everything else in `.env.example` has a default and only needs overriding per environment (e.g. `CORS_ORIGINS` for your real UI domain, `GITHUB_API_BASE` plus `NEXT_PUBLIC_GITHUB_WEB_BASE` for GitHub Enterprise). For any real deployment, treat **`NEXT_PUBLIC_API_BASE`** as effectively required: it is your API's public URL (e.g. `https://api.yourdomain.com`), it is not checked at startup and falls back to `http://localhost:8080`, so if you skip it everything starts normally but the deployed UI cannot reach the API. It is baked into the UI at build time, so set it before building the UI image and rebuild after changing it.

3. **Easiest: create the GitHub App from Clevis, after steps 7 and 8.** It needs the running stack and a signed-in workspace admin, so come back to this step once you have started the stack and created the first admin (the first-run flow in the README's [Get started](../README.md#get-started)). Then open **Settings → GitHub App** and click **Create GitHub App** (optionally under an organization; a read-only choice drops the write permissions for the optional automations). Clevis sends GitHub a manifest that already has every permission, event, callback, setup (with "Redirect on update") and webhook URL, derived from your instance's own addresses, so you only click Create on github.com. Clevis then stores the App's credentials encrypted in its database and uses them immediately, with no restart. Your UI address must be listed in `CORS_ORIGINS`. If `GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY` are set in the environment they take precedence and creation is refused until you remove them. Skip the manual registration below if you do this; to register by hand, which works before the stack is up, use the steps below. The manifest creates a **private** App (`public: false`), which GitHub only lets you install on the account that owns it: an App created under a personal account cannot be installed on organizations. If you need to connect more than one account or organization, open the App's settings on github.com and change its visibility to public (**Advanced → Danger zone → Make public**); a single-account deployment needs no change.

   **Or register the App by hand.** Register a GitHub App on github.com (**Settings → Developer settings → GitHub Apps → New GitHub App**) so users can connect their orgs after the instance is running. The App form asks for three separate URLs — each one is where GitHub sends the browser back to at a different point in the flow, so don't reuse one URL for another's purpose:
   - **Homepage URL** — your deployed UI URL. Shown on the App's public listing page; not used in any redirect.
   - **Callback URL** — `<NEXT_PUBLIC_API_BASE>/auth/github/callback`. GitHub redirects here after a user clicks "Sign in with GitHub" and approves the login. Must match this exact path, or sign-in fails.
   - **Setup URL** (under "Post installation") — `<your UI URL>/settings/github-callback` (the same origin you put first in `CORS_ORIGINS`), with **"Redirect on update"** also checked. GitHub redirects here after a user clicks "Install GitHub App" on the Settings page and finishes installing the App on an org. Setting this URL is what lets Clevis learn the installation happened: on that redirect, the UI records a new `github_installations` row for the org. If the Setup URL field is left blank, GitHub instead redirects to the Homepage URL above — Clevis never sees that callback, so the org never gets connected, and the app silently behaves as if nothing was installed at all (no error, just a permanently empty org).
   - **Account permission — Email addresses: Read-only** (required for "Sign in with GitHub"). Sign-in reads `GET /user/emails` to pick a *verified* address, and a GitHub App user token can only call it with this permission. Without it every GitHub sign-in fails (the API log says `GitHub refused GET /user/emails`); an App created from Clevis already has it.
   - **Webhook** — optional, but recommended: set the webhook URL to `<NEXT_PUBLIC_API_BASE>/webhooks/github`, generate a webhook secret in the same form, and copy that secret into `.env` as `GITHUB_APP_WEBHOOK_SECRET`. Without a webhook configured, Clevis has no way to find out when a user uninstalls the App on GitHub's side, so that org's `github_installations` row is never cleaned up — it just goes stale in the database. The same webhook is how Clevis learns that an installation a member *requested* was later approved by an owner who never reached the Setup URL: it records a notice, and the owner (if they use Clevis) sees a "Waiting to be connected" card in Settings with a Connect button. Without the webhook that approval stays invisible to Clevis.
   - **Webhook events** — subscribe to `Dependabot alert`, `Code scanning alert`, and `Secret scanning alert`, and grant the matching read-only permissions (**Dependabot alerts**, **Code scanning alerts**, **Secret scanning alerts**) under "Permissions & events". Without these, `POST /webhooks/github` never receives `dependabot_alert`/`code_scanning_alert`/`secret_scanning_alert` deliveries at all — GitHub only sends events an App is both permitted to read and subscribed to, silently, with no error on either side. These feed the Security dashboard's per-repo alert data — `apps/worker/src/event_consumer.py` normalizes them into `security_alerts` (post-S6 PR 2).
   - Also subscribe to `Member` and `Organization` — these need only the **Members** organization permission set to **Read-only**. Feeds the Collaborators dashboard's org-membership/repo-access data — normalized into `org_members`/`repo_collaborators` (post-S6 Collaborators PR 1). Don't subscribe to `Membership`/`Team`: `POST /webhooks/github` doesn't ingest them (issue #411 — team-based repo access has no normalizer yet, and ingesting with nothing to consume them just accumulated unbounded rows), so GitHub deliveries for them would only add noise with nothing on the Clevis side reading it.
   - Also subscribe to `Push`, `Pull request`, `Issues`, `Release`, and `Create` (needs the **Contents**, **Pull requests**, **Issues**, and **Metadata** repository permissions at **Read-only**). `apps/worker/src/event_consumer.py` normalizes these into `repo_events`, which powers the Activity Feed and the commit heatmap / Overview aggregates. Without them the Activity Feed still works but falls back to a rate-limited live GitHub read (only the last ~30 org events, no history), and the heatmap/aggregates stay sparse — they're only otherwise seeded by the one-time install-time backfill, which ages out.
   - Also subscribe to `Repository` (needs only the **Metadata** repository permission). When a repo is renamed or transferred, Clevis rewrites the repo names in its scoped check waivers and its PR-nudge / Dependabot-triage opt-ins; without the event they silently stop applying to the repo's new name. The event is acted on directly and not stored.
   - Grant read access to the repository/organization data the security checks and dashboards need: **Contents**, **Metadata**, **Administration**, **Pull requests**, **Issues** and **Actions** (workflow runs, Actions cache list) repository permissions, and **Members** organization permission, all at **Read-only**.
   - **Optional — Clear Actions caches:** the repo Cache page's "Clear caches" needs the **Actions** repository permission at **Read and write**.
   - **Optional — Actions-minutes usage card (issue #294):** to show the Overview page's "Actions Usage" card, grant the App the organization **Administration** permission at **Read-only** (this is what gates `GET /organizations/{org}/settings/billing/usage/summary`, the enhanced-billing usage API — the older `/settings/billing/actions` endpoint it used to call was retired by GitHub on 2025-09-26). Billing data was an explicitly deferred roadmap area; without this permission the card just doesn't render (the API returns a 400 and the query fails silently). No write access is needed.
   - **Optional — "File as issue" (issue #286):** to let admins open a GitHub issue straight from a failed Security check, grant the **Issues** repository permission **Read and write**. Without it the button is still shown, but the create call returns a 403 that the UI surfaces as a "needs Issues: write" hint.
   - **Optional — "Fix this" auto-remediation (issue #287):** to let admins enable a failing security setting in one click from the Security page, grant **Administration** repository permission **Read and write** (branch protection, secret scanning). `Fix this` currently covers: enable secret scanning and apply branch protection to the default branch — the last of which also resolves the "default branch allows force pushes" check. When the branch has *no* protection yet, Clevis applies a conservative default: require 1 PR review, block force-pushes and deletion, no required status checks, and `enforce_admins` **off** (so a repo admin keeps an emergency-merge path — tighten this yourself if you want admins bound too). When the branch is *already* protected, Clevis keeps every existing rule (including required checks with their app binding, review dismissal/bypass lists, last-push approval, and branch lock) and only turns force-pushes off; if the existing rules include push restrictions it can't safely reconstruct, the fix returns a 409 and asks you to make the change manually. Org 2FA enforcement, open Dependabot alerts and code-scanning-alert dismissal are intentionally not automated. Existing installs must re-approve after the permissions are added; without them each fix returns a 400 pointing back here.
   - **Optional — Stale-PR nudges (issue #289):** to let admins nudge open pull requests that have sat without review past a threshold — a one-line comment (idempotent) or a `needs-review` label — grant the **Pull requests** repository permission **Read and write**. The threshold and mode are set in Settings → Instance Configuration: `pr_nudge_stale_days` (default 3) and `pr_nudge_mode` (`off` / `comment` / `label`, default `comment`). Without the permission the "Nudge stale PRs" button on the Pull Requests page returns a 400 pointing here. On-demand only — a periodic background sweep is a separate follow-up.
   - **Optional — Bulk branch-protection apply (issue #288):** to let an org admin apply a branch-protection preset to many repos at once from the Automation page, grant the **Administration** repository permission **Read and write** (same permission "Fix this" uses). The Automation → Branch protection card runs a dry-run diff first, then applies. The preset controls four knobs (required approvals, enforce-on-admins, block force-push, block deletion); every other rule a branch already has — required status checks, code-owner reviews, linear history, etc. — is preserved, and the diff shows exactly what would change. A branch whose protection restricts *who* can push is reported as an error and left untouched. Applied presets can be saved per repo (`automation_repo_settings`). Without the permission every repo comes back 403 and the call returns a 400 pointing here.
   - **Optional — Workflow policy lint + auto-fix PR (issue #291):** the Automation page's "Lint workflows" button scans a repo's `.github/workflows/*.yml` for a `pull_request_target` trigger that checks out untrusted PR code (and for attacker-controlled text interpolated into `run:` scripts). Scanning is read-only and needs no extra permission. **"Open fix PR"** — which flips `pull_request_target` to `pull_request` when the workflow uses no secrets — needs the **Contents**, **Pull requests**, *and* **Workflows** repository permissions at **Read and write** (GitHub blocks pushing `.github/workflows/**` changes without the last). Org-admin only; without the scopes it returns a 400 pointing back here.
   - **Optional — Workflow dispatch (Automation page):** to let an org admin trigger GitHub Actions workflows from the Automation page — one workflow, or "Dispatch all" for every active workflow in the repo — grant the **Actions** repository permission at **Read and write**. Listing workflows and run history needs only **Actions: Read**; the `POST .../dispatches` call (single or bulk) needs **Read and write**, otherwise GitHub returns `403 Resource not accessible by integration` and the Automation page shows a "Workflow dispatch" entry in the "N automations need extra GitHub access" notice. On the legacy PAT fallback, a classic token needs the `repo` scope.
   - **Optional — Dependabot auto-triage (issue #290):** the Automation page can approve (and, if you opt in, merge) low-risk Dependabot PRs. Grant the **Pull requests** repository permission **Read and write** (to approve) and **Checks** plus **Commit statuses** at **Read-only** (to verify every check is green); for `approve_and_merge` mode also grant **Contents** **Read and write** (to merge). **It's disabled per repo by default** — enable it per repo in the Automation page and pick a mode. `approve_only` (the default) only approves; only `approve_and_merge` merges, and "Run for real" is a two-step confirm. A PR is acted on only when *all* hold: the author is `dependabot[bot]`, the bump is patch-level (parsed from the PR body; unparseable → skipped), every check on the head commit is a completed success, and there's no pending or requested-changes human review. There's a per-run cap (5), a dry-run preview, and every decision — acted on or skipped, with the reason — is written to the audit log. Without the permissions the run returns a 400 pointing back here.
   - **Private key** — this is a separate secret from the webhook secret above; GitHub doesn't ask for it on the creation form. After the App is created, open its settings page, scroll to the **"Private keys"** section (near the bottom, under "General"), and click **"Generate a private key"**. This downloads a `<something>.pem` file — open it and copy the *entire* contents, including the `-----BEGIN RSA PRIVATE KEY-----` / `-----END RSA PRIVATE KEY-----` lines, into `.env` as `GITHUB_APP_PRIVATE_KEY`. A `.env` / compose `env_file` value can't span several lines, so write it on **one line, in double quotes, with a literal `\n` between the lines**: `GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----"`. The API converts the `\n` back into newlines, which also covers platforms that inject the variable with literal `\n`. At startup it checks that the value parses as a PEM private key and logs `GITHUB_APP_PRIVATE_KEY is set but is not a valid PEM private key` if not, so a bad paste shows up in the API log immediately instead of as an empty org or a 5xx at the first install-token request.
   - Copy the remaining values into `.env`: `GITHUB_APP_ID`, `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET` (all shown on the same settings page, near the top). The App's slug (used for the "Install GitHub App" link) is read by the API from GitHub using the App credentials and served to the UI at runtime, so nothing needs to be set at UI build time; set `GITHUB_APP_SLUG` on the API only to override it. `NEXT_PUBLIC_GITHUB_APP_SLUG` is still honoured as a fallback.

   **If your GitHub App was registered before the Setup URL field above was documented here:** open the App's settings on github.com, go to the "Post installation" section, and add the Setup URL now. Orgs that already completed installation don't need to reinstall — only new installs and updates will use the new callback page going forward.

   **Connecting more than one account/org:** there's no limit — install the App from the sidebar menu (labeled "Connect account" before you've connected anything, "Switch account" once you have) or the Settings → Connected GitHub accounts button, as many times as you need. Connecting an organization requires you to be a GitHub **owner** of it (Clevis live-checks this against GitHub); if you're only a member, ask an owner to connect it.

   **After the App's permissions are widened:** when a new Clevis release adds an optional write automation (issues #286–#291), existing installations keep working but the new feature stays blocked until a GitHub org owner re-approves the App's updated permission request. Clevis shows affected org admins a "N automations need extra GitHub access" notice in Settings and on the Automation page with a "Review on GitHub" link; the notice clears automatically once the owner approves (via the `installation` `new_permissions_accepted` webhook).

4. (Optional) Configure SMTP so self-registered accounts can verify their email: set `SMTP_HOST`, `SMTP_PORT` (default `587`), `SMTP_SECURITY` (`starttls` by default, for port 587; use `ssl` for implicit TLS on port 465, or `none` for a plaintext internal relay such as MailHog; any other value makes the API refuse to start), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` in `.env`. Without these (a workspace admin can still mark a user's email verified from the org Members page, which is audited), registration still works (it is open by default, see "Security notes" for how to close it) — accounts are created immediately — but they stay unverified and can't accept an org invitation until SMTP is configured and the user clicks the emailed link (signing in with GitHub does not verify an existing self-registered account: Clevis never links a GitHub identity to an existing account by email). Accounts created via first-run `/auth/setup` or "Sign in with GitHub" are verified from the start, regardless of SMTP.

5. (Optional) Give the worker its own Postgres credential, separate from the API's `DB_USER`/`DB_PASSWORD`: set `WORKER_DB_PASSWORD` in `.env`. Row-Level Security (issue #190, migrations 0030/0031/0033/0046/0054) has already landed — setting this switches the worker's live database connection to the dedicated `clevis_worker` role instead of sharing `DB_USER`, so it's actually subject to RLS rather than bypassing it as a superuser. The worker keeps working exactly as before if left unset. It only takes effect via the `db` container's first-ever startup (`docker-entrypoint-initdb.d` scripts only run once, against a fresh, empty data volume). If you're setting this on an **existing** deployment (a `db` volume that's already initialized), run this once by hand instead:

   ```bash
   # 1. docker compose up -d db recreates the db container so it picks up
   #    WORKER_DB_PASSWORD from .env, then re-runs the same init script the
   #    fresh-volume path uses (safe to re-run; if the role already exists it
   #    only sets its password to the current WORKER_DB_PASSWORD) — this
   #    avoids retyping the password into a raw SQL
   #    literal and avoids relying on host-shell vars .env doesn't export.
   docker compose up -d db
   docker compose exec db sh /docker-entrypoint-initdb.d/01-create-worker-role.sh

   # 2. Grant it the table privileges migration 0020 would otherwise apply.
   #    Runs inside the db container so it uses the container's own
   #    POSTGRES_USER/POSTGRES_DB, not unexported host-shell variables.
   docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "GRANT SELECT, UPDATE ON jobs TO clevis_worker; GRANT SELECT ON app_config TO clevis_worker; GRANT SELECT, INSERT ON repo_events TO clevis_worker; GRANT UPDATE (delivery_id) ON repo_events TO clevis_worker; GRANT USAGE, SELECT ON repo_events_id_seq TO clevis_worker; GRANT SELECT, UPDATE ON webhook_deliveries TO clevis_worker; GRANT SELECT (id, github_user_id) ON users TO clevis_worker; GRANT SELECT, DELETE ON memberships TO clevis_worker; GRANT UPDATE (role) ON memberships TO clevis_worker; GRANT INSERT ON audit_logs TO clevis_worker; GRANT USAGE, SELECT ON SEQUENCE audit_logs_id_seq TO clevis_worker; GRANT SELECT (github_login) ON orgs TO clevis_worker;" -c "DO \$do\$ BEGIN IF EXISTS (SELECT FROM pg_tables WHERE schemaname = '"'"'public'"'"' AND tablename = '"'"'repo_event_daily_counts'"'"') THEN GRANT SELECT, INSERT, UPDATE ON repo_event_daily_counts TO clevis_worker; END IF; IF EXISTS (SELECT FROM pg_tables WHERE schemaname = '"'"'public'"'"' AND tablename = '"'"'activity_sync_cursors'"'"') THEN GRANT SELECT, INSERT, UPDATE ON activity_sync_cursors TO clevis_worker; END IF; IF EXISTS (SELECT FROM pg_tables WHERE schemaname = '"'"'public'"'"' AND tablename = '"'"'security_alerts'"'"') THEN GRANT SELECT, INSERT, UPDATE ON security_alerts TO clevis_worker; GRANT USAGE, SELECT ON security_alerts_id_seq TO clevis_worker; END IF; IF EXISTS (SELECT FROM pg_tables WHERE schemaname = '"'"'public'"'"' AND tablename = '"'"'org_members'"'"') THEN GRANT SELECT, INSERT, UPDATE, DELETE ON org_members TO clevis_worker; GRANT USAGE, SELECT ON org_members_id_seq TO clevis_worker; END IF; IF EXISTS (SELECT FROM pg_tables WHERE schemaname = '"'"'public'"'"' AND tablename = '"'"'repo_collaborators'"'"') THEN GRANT SELECT, INSERT, UPDATE, DELETE ON repo_collaborators TO clevis_worker; GRANT USAGE, SELECT ON repo_collaborators_id_seq TO clevis_worker; END IF; IF EXISTS (SELECT FROM pg_tables WHERE schemaname = '"'"'public'"'"' AND tablename = '"'"'org_membership_sync_cursors'"'"') THEN GRANT SELECT, INSERT, UPDATE ON org_membership_sync_cursors TO clevis_worker; END IF; IF EXISTS (SELECT FROM pg_tables WHERE schemaname = '"'"'public'"'"' AND tablename = '"'"'security_alert_syncs'"'"') THEN GRANT SELECT, INSERT, UPDATE ON security_alert_syncs TO clevis_worker; END IF; IF EXISTS (SELECT FROM information_schema.columns WHERE table_schema = '"'"'public'"'"' AND table_name = '"'"'api_tokens'"'"' AND column_name = '"'"'created_by_user_id'"'"') AND EXISTS (SELECT FROM information_schema.columns WHERE table_schema = '"'"'public'"'"' AND table_name = '"'"'orgs'"'"' AND column_name = '"'"'revoke_tokens_on_creator_leave'"'"') THEN GRANT SELECT (id, tenant_id, name, created_by_user_id, revoked_at) ON api_tokens TO clevis_worker; GRANT UPDATE (revoked_at) ON api_tokens TO clevis_worker; GRANT SELECT (tenant_id, revoke_tokens_on_creator_leave) ON orgs TO clevis_worker; END IF; END \$do\$;"'
   ```

   The `repo_event_daily_counts`, `activity_sync_cursors`, `security_alerts`, `org_members`, `repo_collaborators`, `org_membership_sync_cursors`, `security_alert_syncs` and (by column) the `api_tokens` / `orgs` grants are guarded by existence (unlike the others on this line): this step can run before step 7 below has ever applied Alembic migrations on an update to an existing deployment, and an unconditional `GRANT` on a table that doesn't exist yet would fail outright (CodeRabbit finding on #341) — the other grants here predate this guard and are left as-is, not retroactively changed, to keep this fix scoped to what #341 actually added.

   Don't rely on re-running `alembic upgrade head` for step 2 — if the migrations that grant to `clevis_worker` (`0020`, `0036`–`0041`, `0047`, `0065`, `0079`, `0080`, `0089`, `0103`) already applied (as a no-op, since the role didn't exist yet), Alembic considers them done and won't re-run them. The command above covers all of them. The `0089` column grants are guarded by the existence of `0089`'s columns, so on a database not yet migrated to `0089` they are skipped here and the migration applies them itself when step 7 runs (the role exists by then); on a database already at `0089` or later this command grants them directly. The worker's membership-removal handlers need them to revoke a removed member's API tokens, and without them removing a GitHub-sourced member fails with `permission denied for table api_tokens`. Restart the `worker` container afterward to pick up the new credential.

6. (Recommended) Give the API its own non-superuser Postgres credential, separate from `DB_USER`/`DB_PASSWORD`: set `API_DB_PASSWORD` in `.env`. Without this, the API connects as `DB_USER` — the `initdb` bootstrap superuser — which unconditionally bypasses Row-Level Security regardless of `ENABLE`/`FORCE` (issue #330). **This is the only thing that makes RLS enforce API traffic; step 5's `WORKER_DB_PASSWORD` independently makes worker connections subject to RLS.** As of issue #412, most tenant-scoped tables have `FORCE ROW LEVEL SECURITY` set (not just `ENABLE`; `orgs`, `saved_tokens`, `invitations` and `audit_logs` still only have `ENABLE`, and `webhook_deliveries` has no RLS at all) — but `FORCE` only stops a table's *owner* from bypassing RLS, and in the default deployment the owner is exactly this same bootstrap superuser, which bypasses regardless of `FORCE` anyway. Set both this and step 5's `WORKER_DB_PASSWORD` if you want RLS to be real defense-in-depth rather than a no-op; if you leave both unset, tenant isolation rests **entirely** on the application-level `WHERE tenant_id = :t` checks in every query, same as before #412. Same fresh-volume-only caveat as the worker's credential above. If you're setting this on an **existing** deployment, run `docker/provision-api-role-existing-deployment.sh` instead of the fresh-volume init script:

   ```bash
   docker compose up -d db
   docker compose cp docker/provision-api-role-existing-deployment.sh db:/tmp/provision-api-role.sh
   docker compose exec db sh /tmp/provision-api-role.sh
   ```

   Unlike the worker (which needs only the tables its job handlers and event consumer use: `jobs`, `app_config`, the event, alert and roster tables and the sync cursors — the grants in migrations `0020`, `0036`–`0041`, `0047`, `0065` (narrowed `users` read), `0079` (`UPDATE (role)` on `memberships`), `0080` (`security_alert_syncs`) `0089` (narrow `api_tokens` / `orgs` column grants) and the grant of `SELECT (github_login)` on `orgs` (the worker checks a job's account login against its tenant's org; a worker without it skips that check); the authoritative list is every migration that grants to `clevis_worker`, i.e. `grep -l clevis_worker apps/api/alembic/versions/*.py`), the API needs schema `USAGE`, table privileges on every table, and sequence privileges for every serial primary key — this script creates the role and applies all three grant kinds in a single `psql` invocation wrapped in one transaction, so an operator never ends up with a role that has `CONNECT` but no table/schema/sequence privileges (which a failure partway through two separate commands could otherwise leave behind). It's deliberately not placed under `docker/postgres-init/` — that directory auto-runs on every fresh volume, at a point before Alembic has created any tables yet, so its `GRANT ... ON users, orgs, ...` statements would fail on a genuinely fresh volume. Safe to re-run. Restart the `api` container afterwards to pick up the new credential.

   **Rotating `WORKER_DB_PASSWORD` or `API_DB_PASSWORD`.** The password lives in two places that must agree: `.env` (what the container connects with) and the Postgres role (what the database accepts). Changing only `.env` makes the service fail with `password authentication failed for user "clevis_worker"` (or `"clevis_api"`). To rotate:

   ```bash
   # 1. Put the new value in .env, then recreate db so it sees it.
   docker compose up -d db
   # 2. Set the role's password to match (both scripts end with ALTER ROLE ... PASSWORD, so re-running is safe).
   docker compose exec db sh /docker-entrypoint-initdb.d/01-create-worker-role.sh    # worker
   docker compose cp docker/provision-api-role-existing-deployment.sh db:/tmp/provision-api-role.sh
   docker compose exec db sh /tmp/provision-api-role.sh                             # api
   # 3. Restart the service(s) so they pick up the new password.
   docker compose up -d worker api
   ```

   Run only the step-2 command for the credential you changed. Expect a short blip: recreating `db` in step 1 restarts Postgres, and between step 2 and the restart in step 3 the running service still holds the old password, so any *new* connection it opens is refused until it restarts. Do it in a quiet moment.

7. Start the stack:

   ```bash
   docker compose up --build -d
   ```

   This starts the stack but publishes no host ports; see [Reaching the stack](#reaching-the-stack) for how to open it (for a quick local try: add `-f docker-compose.yml -f docker-compose.local.yml`).

   Or, on a tagged release, pull the pre-built API and worker images instead of building them from source:

   ```
   ghcr.io/<owner>/clevis-api
   ghcr.io/<owner>/clevis-worker
   ```

   `docker-compose.yml` only has `build:` entries, so to use these you add an `image:` override for `api` and `worker` (for example in a `docker-compose.override.yml`). The published `clevis-ui` image is **not** portable: `NEXT_PUBLIC_API_BASE` and `NEXT_PUBLIC_GITHUB_APP_SLUG` are inlined into the browser bundle at build time (see step 2), so that image calls the publisher's API URL and cannot reach yours. Always build the UI yourself with your own `NEXT_PUBLIC_*` values (`docker compose build ui`).

8. Verify it's up. The API image has no `curl` and the base compose file publishes no ports, so check from inside the container:

   ```bash
   docker compose exec api python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8080/healthz').read().decode())"   # -> {"status": "ok"}
   ```

   Then open the UI (see [Reaching the stack](#reaching-the-stack)) and continue with the [Get started](../README.md#get-started) flow in the README.

## Reaching the stack

The committed `docker-compose.yml` publishes **no host ports**: it is written for a reverse proxy (Traefik on Coolify) that routes to the `ui` (port 3000) and `api` (port 8080) containers over the internal `clevis` Docker network. Starting it on its own gives a healthy stack that nothing outside Docker can reach. Pick one:

### Local trial over HTTP

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build -d
```

`docker-compose.local.yml` publishes the UI on `http://localhost:3000` and the API on `http://localhost:8080` (bound to `127.0.0.1` only), builds the UI with `NEXT_PUBLIC_API_BASE=http://localhost:8080`, and sets `SESSION_COOKIE_SECURE=false` on the API so "Sign in with GitHub" works over plain HTTP. `CORS_ORIGINS` already defaults to `["http://localhost:3000"]`. Do not use it for anything exposed beyond your machine. (A `docker-compose.override.yml` of your own is only picked up when you do **not** pass `-f` flags; list it explicitly if you use both.)

GitHub cannot deliver webhooks to `http://localhost:8080`, so webhook-driven updates (uninstall cleanup, security alerts) do not run in this setup. To test webhooks locally, use a forwarding service such as Smee and set the GitHub App webhook URL to its proxy URL. Smee is not secure and is for development only.

### Real deployment behind a reverse proxy

Give the UI and the API each a hostname, terminate TLS in the proxy, and set, in `.env` **before building the UI image**:

```bash
NEXT_PUBLIC_API_BASE=https://api.example.com     # baked into the UI bundle at build time; rebuild after changing it
CORS_ORIGINS=["https://app.example.com"]          # JSON array; restart the API after changing it
```

Leave `SESSION_COOKIE_SECURE` at its default (`true`) since the proxy serves HTTPS. If the UI and API are on different sites (not subdomains of one site), also see `SESSION_COOKIE_SAMESITE` in `.env.example`. Any proxy that can reach the `clevis` network works; a minimal [Caddy](https://caddyserver.com) example, run as one more service attached to that network, for example in a `docker-compose.override.yml`:

```yaml
services:
  caddy:
    image: caddy:2
    restart: unless-stopped
    ports: ["80:80", "443:443"]
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data
    networks: [clevis]

volumes:
  caddy_data:
```

```
app.example.com {
    reverse_proxy ui:3000
}
api.example.com {
    reverse_proxy api:8080
}
```

Register the same URLs in the GitHub App (step 3). On Coolify, Traefik does the routing for you; assign the two domains to the `ui` and `api` services instead.

## Leadership digest (optional, issue #292)

Clevis can email each org's admins a periodic summary (security score movement, current
open risk items, recent push activity). It is **off by default** and uses only data
Clevis already stores — no additional GitHub App permission.

- Requires SMTP (the same `SMTP_*` block as email verification above).
- Enable it in **Settings → Instance Configuration → Leadership Digest** (`weekly` or
  `monthly`), or set the `digest_cadence` app-config key directly.
- `digest_poll_seconds` (default `3600`, clamped `[300, 86400]`) controls how often the
  API's background sweep checks whether a digest is due; a tenant is emailed at most once
  per cadence interval, tracked via a `digest.sent` audit-log entry.

## Scheduled security scans (optional)

Without this, an org's score only changes when someone clicks Scan (or CI calls the scan API),
so a drop can sit unnoticed. When enabled, the API re-scans each connected org on a schedule,
stores the result like a manual scan (score history, badge, score API) and sends the usual
score-drop alert. It is **off by default**.

- Enable it in **Settings → Instance Configuration → Scheduled Security Scans** (`daily` or
  `weekly`), or set the `scheduled_scan_cadence` app-config key. Org admins can override this
  per organization (on or off) from the org's settings page.
- It only runs for orgs with a connected GitHub App installation: it never uses a pasted token.
  An org the instance setting leaves off but whose admins switched on runs weekly.
- `scheduled_scan_poll_seconds` (default `3600`, clamped `[300, 86400]`) is how often the sweep
  looks for orgs whose latest scan is older than the cadence. At most a few orgs are scanned per
  check, so a large instance spreads its GitHub API usage across checks. Each run is recorded in
  the audit log as `scan.scheduled`.

## Verifying webhook signatures (generic destinations)

A notification destination of kind **generic webhook** that has a signing secret sends three headers with each
POST. A Slack or Teams destination, and a generic one without a secret, is not signed.

- `X-Clevis-Timestamp`: Unix time in seconds when the request was signed.
- `X-Clevis-Signature`: `sha256=` followed by the hex HMAC-SHA256, keyed with the signing secret, of the
  timestamp, a literal `.`, and the **raw request body bytes**: `HMAC(secret, "<timestamp>.<body>")`.
- `X-Clevis-Event`: the event name (`score_drop`, `new_critical_alert`, ...), not covered by the signature.

To verify, recompute the HMAC over the bytes you received (not a re-serialised copy of the JSON), compare it to
the header with a constant-time function, and reject a timestamp that is too old or too far ahead. Clevis does not
enforce a window for you; 5 minutes (300 s) is a sensible tolerance, and it is what stops someone replaying a
captured request later, since the timestamp is inside the signed text.

Python:

```python
import hashlib, hmac, time

def verify(secret: str, body: bytes, timestamp: str, signature: str, tolerance: int = 300) -> bool:
    try:
        age = abs(time.time() - int(timestamp))
    except ValueError:
        return False
    if age > tolerance:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
```

Node.js (pass the raw `Buffer`, for example from `express.raw({ type: "application/json" })`):

```js
const crypto = require("node:crypto");

function verify(secret, body, timestamp, signature, tolerance = 300) {
  const age = Math.abs(Date.now() / 1000 - Number(timestamp));
  if (!Number.isFinite(age) || age > tolerance) return false;
  const expected = "sha256=" + crypto.createHmac("sha256", secret)
    .update(`${timestamp}.`).update(body).digest("hex");
  const a = Buffer.from(expected), b = Buffer.from(signature);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}
```

Shell, to check a captured request by hand (`body.json` holds the exact body bytes):

```sh
(printf '%s.' "$TIMESTAMP"; cat body.json) | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* /sha256=/'
```

Compare the output with `X-Clevis-Signature`. Do not use it to verify live traffic: a shell `=` comparison is not
constant-time. The secret is write-only in Settings, so keep your own copy; a destination whose secret you lost
needs a new one (Settings, edit the destination).

## Recovering a forgotten password

Users reset their own password from the login page (**Forgot password?**): Clevis emails a single-use link that expires in an hour and signs the account out everywhere, so it needs SMTP (see step 4 above). Signed-in users can change their password under Settings > Profile.

Without SMTP, or if the workspace admin is locked out, an operator with shell access sets it directly:

```bash
docker compose exec api python -m src.cli.set_password owner@example.com
```

It prompts for the new password twice (never taken from the command line), signs the account out everywhere and writes an `auth.password_reset` audit row marked `via: operator-cli`. Accounts created through "Sign in with GitHub" have no password to reset.

## Security notes

- **Sign-up is open by default; lock it down on a public host.** A fresh install ships with `registration_enabled = true`, so after first-run setup anyone who can reach the UI can create an account through `/register`. Without SMTP those accounts stay unverified and cannot accept org invitations, but they can still sign in, get a personal tenant and use the pasted-token features. Once you have created the accounts you need, turn off **Settings → Instance Configuration → Self-Registration** (the `registration_enabled` key, editable by the workspace admin only). With it off, `/auth/register` is refused unless the request carries a valid invitation link for that email, and "Sign in with GitHub" refuses a brand-new user unless they hold a pending invitation for their email. People can still join through an org invitation, so invite teammates rather than leaving sign-up open. Existing accounts are unaffected.
- **Company-only instances: set `allowed_registration_domains` and an email domain is not enough on its own, so verification is enforced.** When that list is set, or SMTP is configured, a self-registered account gets no session until its owner follows the emailed verification link, and cannot sign in before then (an unverified `someone@corp.example` proves nothing). Without SMTP, only a workspace admin can mark an account verified (the org Members page, or `POST /auth/admin/verify-email`), so configure SMTP for a domain-restricted instance. Instances with neither setting keep instant sign-up. Sessions issued before this applied stay valid until they expire; use "Sign out of all devices" or rotate `AUTH_SECRET` to end them.
- **Row-Level Security is opt-in, not on by default.** Tenant-scoped tables have RLS policies (`FORCE` is set on most; `orgs`, `saved_tokens`, `invitations` and `audit_logs` only have `ENABLE`, and `webhook_deliveries` has no RLS because the webhook receiver has no tenant context), but in the default deployment both the API and worker connect as the Postgres bootstrap superuser (`DB_USER`), which bypasses RLS unconditionally. Tenant isolation in a default deployment is enforced **entirely at the application layer** — every query is expected to filter by `tenant_id`, and that's the only thing standing between one tenant's data and another's. Set `API_DB_PASSWORD` (step 6) and `WORKER_DB_PASSWORD` (step 5) if you want RLS to actually enforce isolation as a second, independent layer. Both services log a one-time `Row-Level Security is NOT enforced` warning at startup while they connect as a superuser or `BYPASSRLS` role, so you can tell which posture you are in; see below to switch.
- **How the session token is held depends on how the user signed in.** "Sign in with GitHub" sets the JWT as an httpOnly `clevis_session` cookie. Password sign-in (`/auth/setup`, `/auth/register`, `/auth/login`) returns the JWT in the response body instead; the UI keeps it in the browser's `localStorage` and sends it as an `Authorization: Bearer` header, so any script running on the UI's origin (for example via an XSS bug) can read it. The API accepts either form. Revoke sessions with sign-out (per session) or "sign out of all devices".
- The session cookie is configured with `SESSION_COOKIE_SECURE` (default `true`; set `false` only for local HTTP dev, never in production — a `Secure` cookie is not sent over plain HTTP), `SESSION_COOKIE_SAMESITE` (default `lax`; use `none` when the UI and API are on different sites, which also requires `SESSION_COOKIE_SECURE=true`) and `SESSION_COOKIE_DOMAIN` (default unset, i.e. host-only). `SESSION_COOKIE_SECURE` and `SESSION_COOKIE_DOMAIN` also apply to the short-lived OAuth `state` cookie set at the start of GitHub sign-in; that cookie is always `SameSite=Lax` (it must be sent on the top-level redirect back from github.com), so `SESSION_COOKIE_SAMESITE` does not affect it. Because `none` makes the browser send the session cookie on cross-site requests, the API refuses any state-changing request (`POST`/`PUT`/`PATCH`/`DELETE`) that carries the session cookie, no `Authorization` header and an `Origin` that is neither listed in `CORS_ORIGINS` nor the API's own origin (403), so list every UI origin there. These are optional environment variables; see `.env.example`.
- **Security response headers are set by the app, so a bare deployment is not frameable.** The UI sends `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'` (clickjacking), `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin` and `Strict-Transport-Security: max-age=15552000` (ignored over plain HTTP, no `includeSubDomains`). The API sends `X-Content-Type-Options: nosniff` on every response and `Cache-Control: no-store` on `/auth/*`. There is deliberately no full `Content-Security-Policy` for scripts and styles yet; add one at your proxy if you need it, and your proxy may override or extend any of these.
- **Client IPs are only as trustworthy as your proxy.** *Upgrade note: the default used to be `*`; it is now loopback plus the private ranges below, so a proxy that reaches the API from a public address must list its address in `FORWARDED_ALLOW_IPS` (or set `*` if it cannot be listed) or the API stops seeing real client IPs and https.* The API runs uvicorn with `--proxy-headers` and, by default, trusts forwarded headers only from loopback and the private ranges Docker allocates networks from (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`), so a proxy on the compose network is trusted and a peer on a public address is not. A trusted peer's `X-Forwarded-For` sets the client address. That address feeds the per-IP rate limits (login, register, forgot-password, the public badge) and the `ip` stored in `auth.*` audit rows and the session list. If your edge **overwrites** the header with the real client address, the default is fine because the API is only reachable through it. If it **appends** to a value the caller supplied, a caller can choose the address the limiter sees (dodging per-IP limits) and forge the IP in audit and session rows; fix that at the proxy (overwrite or strip the header at the entry point). Which one your proxy does depends on its configuration (Traefik, for instance, replaces `X-Forwarded-*` from clients it does not trust unless it is told to trust them, while some CDNs append), so verify it by sending a request with a forged `X-Forwarded-For` and looking at the `ip` in the resulting audit or session row. As defence in depth, set `FORWARDED_ALLOW_IPS` in `.env` (read through the api service's `env_file`) to the proxy's address or its Docker network CIDR, for example `172.18.0.0/16`, so the API ignores forwarded headers from any other peer. If your proxy reaches the API from a public address, list that address or its CIDR in `FORWARDED_ALLOW_IPS`; use `*` only when you cannot (it also trusts forwarded headers from any other peer that can reach the API; before this default changed, `*` was the default). Check the Docker network's subnet with `docker network inspect`; a value that does not include the proxy makes the API see every request as coming from the proxy.
- Restrict API ingress behind your reverse proxy/SSO; the base `docker-compose.yml` deliberately publishes no host ports (Traefik-only) for this reason.
- **An org connected by pasting a token is re-checked at a workspace admin's GitHub sign-in with the org's saved token.** Only a workspace admin's sign-in can read the saved token, so an org admin who is not a workspace admin gets `no_saved_pat` and keeps the membership. If GitHub no longer shows the grant the Clevis membership is revoked or demoted (never the last admin). That proof needs a classic token with the `read:org` scope: GitHub answers 404 both for "not a member" and for "this token may not see memberships", and a fine-grained token cannot be told apart from the second case. Such a membership is left in place and each sign-in records a `membership.pat_unverified` audit row with the reason (no saved token, no linked GitHub login, a lookup that failed, or a token that cannot see the membership), so an admin who has left the org does not keep the role unnoticed: have a workspace admin sign in after saving a classic token with `read:org`, or install the GitHub App, for authoritative removal.
- Prefer GitHub App auth over the legacy personal-access-token path for anything beyond local testing — tokens are Fernet-encrypted at rest either way, but App installation tokens are short-lived and scoped per-org.


### Enabling Row-Level Security enforcement

RLS stays opt-in because turning it on changes which database roles the API and worker connect as, which an existing deployment has to provision by hand (the role-creation init scripts only run against a brand-new data volume). Nothing here is required, but it is recommended for any multi-tenant instance.

**Check where you are.** On startup the API and worker each log `Row-Level Security is NOT enforced ...` when their database role is a superuser, has `BYPASSRLS` or owns the tables (an owner skips policies on tables that only have `ENABLE`). No such line (and no `could not determine whether Row-Level Security applies` line, which means the check itself failed) means the role is subject to RLS. To see whether the dedicated roles exist and are least-privilege, list the database roles:

```bash
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\du"'
```

`clevis_api` and `clevis_worker` should appear with no `Superuser` and no `Bypass RLS` attribute. (This shows which roles exist, not which one a service is using; the startup log does.)

**Cut over an existing deployment.**

1. Back up the database (`pg_dump`). The steps below only create roles and grants and change which credential the services use; they do not modify your data, but you want a restore point before changing how production connects.
2. Set `API_DB_PASSWORD` and `WORKER_DB_PASSWORD` in `.env` (`openssl rand -hex 32` for each).
3. Provision the roles on the existing volume: step 6 above (`docker/provision-api-role-existing-deployment.sh`) for the API, and step 5 above for the worker. Run them while the stack is up; they are idempotent.
4. Restart the API and worker (`docker compose up -d`). Migrations still run as `DB_USER`; only the runtime connection changes.
5. Confirm: neither service logs the `NOT enforced` warning, `/healthz` is ok, and sign-in, the Overview page and a scan work. A `permission denied for table ...` error in the API or worker log means a grant is missing: re-run the provisioning script for that role (new tables added by later migrations need their grants too).

**Roll back.** Unset `API_DB_PASSWORD` / `WORKER_DB_PASSWORD` and restart. The services go back to connecting as `DB_USER`, as before. The `clevis_api` / `clevis_worker` roles stay valid logins with their old passwords; if you want them gone, `ALTER ROLE clevis_api NOLOGIN` (and the same for `clevis_worker`) or drop them once nothing uses them.

## Secrets, backups and upgrades

### What `AUTH_SECRET` and `JOB_SECRET_KEY` protect

Clevis has two long-lived secrets. Neither can be recovered from the database, so keep a copy of both somewhere other than the server (a password manager or your secrets store).

**Where they live.** If `JOB_SECRET_KEY` and `AUTH_SECRET` are set in `.env`, that value wins. In the default `docker compose` install they are left empty in `.env`, and the one-shot `init-secrets` service generates each once onto the `job-secret` and `auth-secret` named volumes (Compose project `clevis`, so `clevis_job-secret` and `clevis_auth-secret`); the API and worker read them from there at startup. So with empty variables the secrets are **not in `.env`**: they are in those two volumes, which have to be backed up and restored with the database (see "Backup and restore"). To read a value (to store it in a password manager, or to copy it into `.env`):

```bash
docker compose exec api cat /run/clevis/job/job_secret    # JOB_SECRET_KEY
docker compose exec api cat /run/clevis/auth/auth_secret  # AUTH_SECRET
```

Run these only for a secret that is **empty** in `.env`. A value in `.env` wins over the generated file, so for such a secret these commands print a value that is *not* the one in use, and copying it into `.env` would change the secret and leave everything encrypted under the old one unreadable. For a secret set in `.env`, `.env` is the copy to keep.

Multi-replica or multi-host deployments cannot use the per-host volumes and must set one shared value in `.env`.

| Secret | Protects | If you change or lose it |
|--------|----------|--------------------------|
| `AUTH_SECRET` (at least 32 characters) | Signs every session token, the GitHub sign-in `state`, and the password-reset and email-change links. | Everyone is signed out; sign-in links already in flight (GitHub sign-in started, reset or email-change emails already sent) stop working. Nothing stored is lost: API tokens, the badge, connected orgs and all data are unaffected, and users just sign in again. |
| `JOB_SECRET_KEY` | Derives the key that encrypts tokens saved in Settings, notification destinations (webhook URL, signing secret, email recipients), the GitHub token inside each queued job, and the private key, client secret and webhook secret of a GitHub App created from Settings → GitHub App. The API and the worker must have the same value. | Nothing is deleted, but the encrypted values become unreadable: saved tokens are treated as absent (an org that only has a saved token stops resolving a GitHub token), every destination fails to send (each attempt is audited as `notification.sent` with `ok: false`), jobs queued before the change fail to decrypt, and a GitHub App created from Settings reads as absent (every `POST /webhooks/github` answers 503, installation tokens cannot be minted and "Sign in with GitHub" reports "not configured" until the `GITHUB_APP_*` environment variables supply the App: Settings cannot create a new App while the stored row cannot be decrypted, and GitHub shows an App's secrets only once, so register or reuse the App on GitHub and put its credentials in `.env`). The database keeps the old ciphertext, so restoring the old key brings everything back. |

`JOB_SECRET_KEY` has no versioned ciphertext, but it can be rotated without re-entering anything: retired keys listed in `JOB_SECRET_KEY_PREVIOUS` are used to decrypt only, and `python -m src.cli.rotate_secret_key` re-encrypts what is stored with the new key (see below). A key shorter than 32 characters works but is logged as a warning at startup; replacing it is a rotation like any other.

### Rotating `AUTH_SECRET`

1. Generate a new value (`openssl rand -hex 32`) and put it in `.env`.
2. Restart the API (`docker compose up -d api`). The worker does not read it.
3. Tell users they will be asked to sign in again. Do this at a quiet time; there is nothing to migrate.

### Rotating `JOB_SECRET_KEY`

Without losing anything (recommended):

1. Back up the database and your `.env`. Generate the new key (`openssl rand -hex 32`).
2. Find the **current** key. If `JOB_SECRET_KEY` is set in `.env`, that is it. If it is empty (the default single-host setup), the active key is the generated one in the `job-secret` volume: `docker compose exec api cat /run/clevis/job/job_secret`. Copy it somewhere safe; you need it in the next step.
3. In `.env` set `JOB_SECRET_KEY` to the new key and `JOB_SECRET_KEY_PREVIOUS` to the old one from step 2 (comma-separated if you have rotated before). The worker receives both through `docker-compose.yml`.
4. Restart, worker first: `docker compose up -d worker`, then `docker compose up -d api`. Recreating the API first would let it queue jobs under the new key while the old worker, which depends on the API being healthy, still holds the old one and cannot decrypt them. A worker that is stopping hands the jobs it has not started back to the queue. Everything stored under the old key still decrypts; new values are written with the new key.
5. Re-encrypt what is stored: `docker compose exec api python -m src.cli.rotate_secret_key` (report only), then again with `--apply`. It covers saved tokens, notification destinations and the stored GitHub App credentials, locks each row while it rewrites it (a save made at the same moment is not lost), and reports any value that no configured key can open (those are left untouched). The report counts every value it can decrypt, including ones already under the new key, so it never reaches zero: the run is complete when `--apply` exits with code 0 and reports `unreadable: 0`.
6. Once that has finished and no job is `queued` or `processing` (a queued job carries its token under the key it was queued with), remove `JOB_SECRET_KEY_PREVIOUS` and restart.

If you have lost the old key, set the new key and re-enter what is stored; nothing else can recover it. Re-enter each saved token and each notification destination's URL, signing secret or recipients in Settings (they are write-only, so make sure you still have them), and supply the GitHub App credentials again: Settings cannot recreate an App while its stored row cannot be decrypted, so register the App manually (or generate a new private key and client secret for the existing one on GitHub) and put `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` and the other `GITHUB_APP_*` values in `.env`, which win over the stored ones. A destination that cannot be decrypted keeps failing to send, audited as `notification.sent` with `ok: false`, until you do.

To roll back after step 4, keep both keys available: put the old key back in `JOB_SECRET_KEY` and put the **new** key at the front of `JOB_SECRET_KEY_PREVIOUS`, keeping every other retired key after it (rotating `K1` to `K2` leaves `K1,K0` as previous; rolling back gives current `K1`, previous `K2,K0`), restart (worker first), and run `rotate_secret_key --apply` again to move everything back under the old key before you drop the new one. Values the restarted API already wrote under the new key would otherwise become unreadable. Restoring a database backup taken before the rotation also works.

### Backup and restore

Back up three things together: the Postgres database, your `.env` (the `DB_*` values, the GitHub App values, and `JOB_SECRET_KEY` / `AUTH_SECRET` if you set them there), and, if **either** of those two is empty in `.env`, the `clevis_job-secret` and `clevis_auth-secret` volumes (a restore from `.env` and the database alone would generate a new key for the empty one and could not read what the old one encrypted). A database backup without `JOB_SECRET_KEY` restores fine but leaves the encrypted values unreadable, as above, and a fresh host generates new keys rather than reusing the old ones. Redis holds only the webhook queue (every delivery is also stored in `webhook_deliveries`, and the re-enqueue sweep recovers rows that missed the queue), so it does not need a backup.

**The scripts.** `scripts/backup.sh` and `scripts/restore.sh` do all of this in one step, for the Compose deployment:

```bash
sh scripts/backup.sh [output-dir]              # default ./backups; writes clevis-backup-<UTC timestamp>.tgz (0600)
sh scripts/restore.sh backups/clevis-backup-20260101T000000Z.tgz   # onto a fresh host, with the same .env
```

The archive holds the `pg_dump` and the `job-secret` and `auth-secret` volumes together (so it contains both secrets: store it like a password, next to your `.env`, which is not included). `backup.sh` refuses to overwrite an existing archive and prints what it saved. `restore.sh` restores the two volumes before anything starts (so `init-secrets` keeps them instead of generating new ones), starts only `db`, waits for it to accept connections, then loads the dump, and stops if a secret volume already holds a different secret or the database already has tables (`--force` overrides both). Afterwards run `docker compose up -d`. If you start the stack with override files, export `COMPOSE_FILE` (for example `COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml`) before running them. CI backs a stack up, destroys it with `docker compose down -v`, restores it and checks the data and both secrets came back. The manual commands the scripts replace:

```bash
# Backup (run on the host; writes a plain-SQL dump)
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > clevis-$(date +%F).sql

# Backup of the generated secrets (skip only if BOTH are set in .env). The archive holds both secrets: store it like a
# password. The file is created 0600 (the umask applies to the redirection on your host, not inside the container);
# an archive of the same name is removed first so its old, possibly looser, mode is not kept.
( umask 077; f="clevis-secrets-$(date +%F).tgz"; rm -f "$f"
  docker run --rm -v clevis_job-secret:/job:ro -v clevis_auth-secret:/auth:ro busybox tar czf - -C / job auth > "$f" )
```

To restore onto a fresh volume: set the same `.env` (the same `DB_*`, `API_DB_PASSWORD` / `WORKER_DB_PASSWORD` and both secrets), and if the secrets were on the volumes, put them back **before the first start** so `init-secrets` finds them instead of generating new ones (`docker volume create clevis_job-secret; docker volume create clevis_auth-secret; docker run --rm -v clevis_job-secret:/job -v clevis_auth-secret:/auth -v "$PWD":/backup busybox tar xzf /backup/clevis-secrets-YYYY-MM-DD.tgz -C /`; the files keep their app-uid ownership). Then start only the database and wait until it has finished initializing, which on a new volume includes the role-creation scripts the dump's `GRANT`s need (`docker compose up -d db`, then wait for the *second* "ready to accept connections" line in `docker compose logs db`: the first one is the temporary server the image runs during initialization). Load the dump only once that has appeared, and stop if the load reports an error instead of carrying on to the next step (`docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" "$POSTGRES_DB"' < clevis-YYYY-MM-DD.sql`), then `docker compose up -d`. Test a restore before you need one.

### Upgrading

1. Back up the database (above) and note the current commit.
2. `git pull`, then `docker compose up -d --build`. The UI image bakes in `NEXT_PUBLIC_*` values at build time, so rebuild it rather than only pulling.
3. Database migrations run automatically when the API container starts (`alembic upgrade head` in `apps/api/entrypoint.sh`, as the `DB_USER` credential). The worker only starts once the API reports healthy, but that ordering does not stop a worker that is already running while the API container is replaced and migrates. Stop it first with `docker compose stop worker` (before step 2), and start it again with `docker compose up -d worker` once the API reports healthy; watch the API logs (`docker compose logs -f api`) until `/healthz` is ok.
4. Migrations only move forward. To roll back after a bad upgrade, restore the pre-upgrade backup together with the previous commit; do not run `alembic downgrade` against production data.
5. If you use the dedicated database roles, a `permission denied for table ...` error after an upgrade means a grant is missing: re-run the provisioning script for that role (see "Enabling Row-Level Security enforcement").

## Observability

- All Compose services use Docker’s `json-file` driver. Each container rotates its logs at `10m` and keeps at most three files, including the active log.
- The API has request-ID-tagged logs and a health endpoint at `/healthz`.
- The worker logs each job's outcome (done/failed) as it processes the queue.

### System status page

Settings → System status (workspace admins only, backed by `GET /internal/status`) shows in one place whether the database is reachable, how many jobs are queued and how long the oldest has waited, whether a running job's heartbeat is stale, the jobs that failed in the last 24 hours with their error text, the webhook backlog, whether Redis is up and the event consumer is reporting in, whether SMTP is configured, whether the GitHub App credentials are set and whether the API container can reach GitHub. A row that is not green links back here. Typical causes: a growing queue or no consumer heartbeat means the worker container is down or stuck (`docker compose logs worker`, then `docker compose restart worker`); a webhook backlog with Redis down means Redis needs attention first; "GitHub API not reachable" is the API container's outbound network or `GITHUB_API_BASE`.

### Operator metrics (`/internal/metrics`)

The API serves Prometheus text at `GET /internal/metrics` for the things that stall without an error: the job queue, the webhook backlog, the event consumer, each org's scan age and failing notification destinations. It is instance-wide and read live. Authenticate with `Authorization: Bearer <METRICS_API_TOKEN>` (set `METRICS_API_TOKEN` in `.env` to a long random value and recreate the API container with `docker compose up -d api`, since a running container keeps its old environment and the scraper would get 401 until then; it is read-only and separate from `WORKER_API_TOKEN`, which can mint GitHub installation tokens and must not be given to a scraper) or with a workspace admin's session token. Anyone else gets 401/403.

| Metric | Meaning |
| --- | --- |
| `clevis_jobs{status}` | Jobs by status (`queued`, `processing`, `failed`, `done`). |
| `clevis_jobs_oldest_queued_age_seconds` | Age of the oldest queued job; 0 when none. Grows when no worker is claiming. |
| `clevis_jobs_processing_stalest_heartbeat_age_seconds` | Longest time since a processing job last touched its heartbeat (normally under ~10 s). |
| `clevis_webhook_deliveries{status}` | Stored deliveries by status (`queued`, `queue_failed`, `queue_abandoned`, `processed`, `dropped`). |
| `clevis_webhook_deliveries_oldest_backlog_age_seconds` | Age of the oldest `queue_failed` delivery, or `queued` one that has a tenant. A `queued` delivery with no tenant (an event for an installation Clevis does not know) is acknowledged and left queued on purpose until retention purges it, so it is not counted. |
| `clevis_last_scan_age_seconds{org}` | Seconds since each connected org's newest stored scan (any scan: scheduled, manual or API). Absent for an org never scanned, so alert with `absent(...)` or `> 86400 * 2`. |
| `clevis_destination_failures{org}` | Notification destinations whose most recent send failed, per org (0 when all are healthy). A failing destination also shows a "failing" badge in Settings. |
| `clevis_redis_up` | 1 when the API could read Redis. When 0 the stream metrics below are left out; the database ones are still served. |
| `clevis_event_stream_length`, `clevis_event_stream_pending`, `clevis_event_stream_lag` | Retained entries, delivered-but-unacknowledged entries and (Redis 7+) not-yet-delivered entries of the webhook stream's consumer group. |
| `clevis_event_stream_group_present` | 0 when the consumer group does not exist. |
| `clevis_event_consumer_heartbeat_age_seconds` | Seconds since the worker's event consumer last proved it was alive: at startup, after each completed cycle, and (at most every 10 s) while it waits on a busy tenant lock, so a long sweep keeps it near zero without a cycle having finished. The worker publishes it to Redis with a 120 s TTL, so the series **disappears** when the consumer is down: alert on `absent(...)`. |

Example Prometheus setup. The scrape job goes in `prometheus.yml` and the alert rules in a separate file it references with `rule_files` (Prometheus rejects `groups:` in its main config):

```yaml
# prometheus.yml
rule_files:
  - /etc/prometheus/clevis_rules.yml
scrape_configs:
  - job_name: clevis
    metrics_path: /internal/metrics
    scheme: https  # the bearer token must not cross the network in cleartext; terminate TLS at your proxy
    authorization: { type: Bearer, credentials_file: /etc/prometheus/clevis_token }
    static_configs: [{ targets: ["clevis-api.internal:8080"] }]
```

```yaml
# /etc/prometheus/clevis_rules.yml
groups:
  - name: clevis
    rules:
      - alert: ClevisJobsNotBeingClaimed
        expr: clevis_jobs_oldest_queued_age_seconds > 900
        for: 5m
      - alert: ClevisJobStalled
        expr: clevis_jobs_processing_stalest_heartbeat_age_seconds > 300
        for: 5m
      - alert: ClevisWebhookBacklog
        expr: clevis_webhook_deliveries_oldest_backlog_age_seconds > 1800
        for: 10m
      # Redis being unreachable also removes the heartbeat series, so "consumer down" is only claimed while
      # Redis answers; a Redis outage has its own alert below.
      - alert: ClevisRedisUnavailable
        expr: clevis_redis_up == 0
        for: 5m
      - alert: ClevisEventConsumerDown
        expr: (absent(clevis_event_consumer_heartbeat_age_seconds) and on() clevis_redis_up == 1) or clevis_event_consumer_heartbeat_age_seconds > 120
        for: 5m
      - alert: ClevisEventStreamBacklog
        expr: clevis_event_stream_pending > 100 or clevis_event_stream_lag > 1000
        for: 10m
      # Redis reports a null lag once undelivered entries have been trimmed, and Redis before 7 never reports one;
      # the API then leaves `clevis_event_stream_lag` out and the rule above cannot see that backlog. Drop this
      # alert on Redis < 7, where it would always fire.
      - alert: ClevisEventStreamLagUnavailable
        expr: absent(clevis_event_stream_lag) and on() (clevis_redis_up == 1 and clevis_event_stream_group_present == 1)
        for: 15m
```


## Optional: hardened containers and an isolated backend network

`docker-compose.hardened.yml` is an opt-in override for the production stack (the default `docker-compose.yml` is unchanged):

```bash
docker compose -f docker-compose.yml -f docker-compose.hardened.yml up -d
```

It needs Docker Compose v2.24.4 or newer and does three things:

- **An internal backend network.** `db` and `redis` live only on `backend`, a network with no route to or from the outside, so the internet-facing `ui` container cannot reach them. `api` and `worker` join it as well as the normal `clevis` network (GitHub, and the reverse proxy for the api).
- **Read-only root filesystems** for every service, with tmpfs only where one writes at run time (`/tmp`, which holds the worker's heartbeat file, and Next.js's cache). The named volumes stay writable.
- **A minimal capability set** for `db` and `redis`. `db` still drops to the postgres user. `redis` does **not**: its Compose command is wrapped in `sh -c` so it can refuse an empty password, which skips the image's switch to the redis user, so Redis runs as root with exactly the capabilities that needs (`CHOWN`, `SETUID`, `SETGID`, `DAC_OVERRIDE`, `FOWNER`) and nothing else.

What to check before using it: anything you attached to the `clevis` network yourself to reach `db` or `redis` (a backup job, an admin shell) can no longer do so; attach it to `backend` instead (`docker network connect <project>_backend <container>`). Coolify adds its own network to services it deploys, so try this on a staging copy first. Each setting was checked against the images the stack uses (the databases start, the api and worker run, the UI serves its pages), but your own additions are not covered.

The API role (`clevis_api`) also holds write grants on a few tables only the worker writes (`repo_events` and the other event tables): they exist because the worker's tests run as that role in CI, and the API itself deletes from `repo_events` and updates `security_alerts` in its retention and alert sweeps. They are left in place because revoking a privilege the API needs would fail at run time, not at deploy time.

### Dependency hash pinning

`apps/api/requirements.lock` and `apps/worker/requirements.lock` pin every dependency, direct and transitive, to an exact version and its release-file hashes; the Dockerfiles install them with `pip install --require-hashes`, so a tampered or substituted package fails the image build. The local `clevis-checks` package is built with hash-checked build tools too (`packages/checks/build-requirements.lock`, built without isolation), so no unchecked package is fetched during the build. `requirements.txt` stays the list of direct pins (what Dependabot bumps). After changing it, run `sh scripts/compile-requirements.sh` (it resolves inside the same Python image the Dockerfiles use) and commit the `.lock` files; `apps/api/tests/test_requirements_lock.py` fails if they disagree.

## Stopping and redeploying the worker

On `docker stop` or a redeploy the worker stops claiming jobs, lets the job it is running finish, and then exits. The compose file gives it `stop_grace_period: 600s` for that (a security alert backfill of a large org can run for several minutes); if you run jobs that can take longer, raise it. The wait only applies while a job is running: an idle worker exits at once. A job still running when the grace period ends is killed and is recovered by the reclaim sweep after 30 minutes, which uses up one of its retries.

