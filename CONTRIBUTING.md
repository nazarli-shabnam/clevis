# Contributing to clevis

Thanks for helping improve clevis. This document describes how to work in the repo so your changes match what CI expects.

## Project layout

| Path | Role |
|------|------|
| `apps/ui` | Next.js UI (Node 22+, Bun; the image runs Node 26) |
| `apps/api` | Python API |
| `apps/worker` | Python worker |
| `packages/checks` | `clevis-checks` shared Python library |
| `docker-compose.yml` | Full-stack Docker Compose (no profiles -- everything starts on a plain `up`) |

## Prerequisites

- **Node.js 22** (same as CI)
- **Bun** (same as CI; used for `apps/ui` installs/scripts)
- **Python 3.12** (for API/worker checks)
- **Docker** (for image build verification)

## Initial setup

1. Clone the repository.
2. From the **repository root**, install tooling and enable Git hooks:

   ```bash
   npm ci
   ```

   The `prepare` script registers Husky. After this, commits run local checks (see below).

3. Install UI dependencies when working on the frontend:

   ```bash
   cd apps/ui
   bun install --frozen-lockfile
   ```

4. Set up Python, the environment file and a database for the API tests:

   ```bash
   pip install -r apps/api/requirements.txt -r requirements-test.txt
   pip install -e packages/checks
   cp .env.example .env    # fill in the values; the API needs DATABASE_URL, REDIS_URL, JOB_SECRET_KEY and AUTH_SECRET
   ```

   The Python tests run against a real Postgres that the machine running `pytest` can reach:

   ```bash
   docker run --rm -d --name clevis-test-db -p 127.0.0.1:5432:5432 \
     -e POSTGRES_USER=clevis -e POSTGRES_PASSWORD=clevis -e POSTGRES_DB=clevis postgres:17
   # in .env: DATABASE_URL=postgresql+psycopg://clevis:clevis@127.0.0.1:5432/clevis
   ```

   They also need a Redis it can reach. The compose `redis` service publishes no port either, so start a
   throwaway one (the tests **flush it**, so never point them at a Redis whose data you care about):

   ```bash
   docker run --rm -d --name clevis-test-redis -p 127.0.0.1:6379:6379 redis:8-alpine
   # in .env: REDIS_URL=redis://127.0.0.1:6379/0
   ```

   Migrate once, then check it:

   ```bash
   cd apps/api
   python -m alembic upgrade head
   cd ../..
   pytest -q apps/api/tests/test_health.py
   ```

   `docker compose up db` runs the app's own database, but the compose file publishes no host port for it, so tests running on the host cannot connect to it (see issue #2021). [AGENTS.md](AGENTS.md) (Running locally) has the full-stack commands.

## Working from a fork

In a fork, `origin` is your copy and its `main` can be out of date. Add this repository as `upstream` once:

```bash
git remote add upstream https://github.com/nazarli-shabnam/clevis.git
```

Fetch it before you start work, and again before you run the coverage checks or add a migration:

```bash
git fetch upstream
```

The `diff-cover` commands below compare against `upstream/main`. If you cloned this repository directly, use `origin/main` instead.

## Line endings

The repo uses `.gitattributes` so text files are stored with **LF**. On Windows, let Git handle normalization (`core.autocrlf` is usually fine with `true` or `input`). Shell hook scripts (`.husky/*`) should stay LF.

## Git hooks (Husky)

After `npm ci` at the **repository root**, Git uses Husky (`core.hooksPath` → `.husky/_`). Then:

- **`pre-commit`** runs before the commit is recorded. It runs `bun run typecheck && bun run lint && bun run build` in `apps/ui`, so every commit includes a full production Next.js build. Install UI deps (`cd apps/ui && bun install --frozen-lockfile`) so this can succeed.
- **`pre-push`** runs before a push. It runs `bun run test && bun run build` in `apps/ui`, then `pytest -q` from the repo root. The Python tests hit a real Postgres, so start one first (Initial setup, step 4); see [AGENTS.md](AGENTS.md) (Running locally and Commands).
- **`commit-msg`** runs **immediately after** you supply a message—whether from `git commit -m "your subject"` or from the editor. It runs the same [Commitlint](https://commitlint.js.org/) rules as CI ([Conventional Commits](https://www.conventionalcommits.org/) via `@commitlint/config-conventional`), with **`--verbose`** output like the workflow.

If Commitlint fails, **Git does not create the commit**. You will see the errors in your terminal; fix the message and run `git commit` again (no need to wait for CI to discover the problem).

**Hooks not running?** Run `npm ci` (or `npm install`) once at the repo root. If you only install dependencies under `apps/ui`, root Husky never runs and commits will not be checked locally.

(This root install is npm, not Bun — it's only for the tiny commitlint/Husky devDependency set at the repository root and is unrelated to the `apps/ui` Bun migration.)

To bypass hooks in exceptional cases (not recommended for routine work): `git commit --no-verify`.

**Dry-run a message without committing** (from repo root, after `npm ci`):

```bash
printf '%s\n' 'feat(ui): example valid message' | npx --no -- commitlint --verbose
```

## Commit messages

Use **Conventional Commits**, for example:

- `feat(ui): add repo filter to sidebar`
- `fix(api): handle rate-limit responses`
- `chore: bump worker deps`

CI runs Commitlint on the commits in each pull request, so messages that do not follow the convention will fail the **Commit Messages** check.

## Testing

**Bug-fix PRs must include a regression test** that exercises the failure scenario described in the linked issue — not just a description or manual test-plan checklist. A fix without a test that would have caught the original bug is not considered complete.

Two established patterns to follow, depending on what you're testing:

- **Pure-function unit test** — for logic extracted into a small helper (e.g. `apps/ui/lib/repo-segment.ts`, `apps/ui/lib/token-resolve.ts`, or a Python function). Plain `describe`/`it` (UI) or a `test_*` function (Python), no rendering or mocking needed. See `apps/ui/tests/lib/repo-segment.test.ts` or `apps/ui/tests/lib/token-resolve.test.ts`.
- **Hook/component test with mocked I/O** — for behavior that lives in a React hook or component (e.g. `useAuth`, `AuthGuard`) or a Python function that hits the network/DB. On the UI side, use `renderHook`/`render` from `@testing-library/react` with `vi.stubGlobal("fetch", ...)` or `vi.mock(...)` to control responses — see `apps/ui/tests/lib/auth-context.test.tsx` or `apps/ui/tests/components/auth-guard.test.tsx`. On the Python side, tests run against a real Postgres database inside a transaction/savepoint (see `apps/api/tests/conftest.py`) rather than mocking the DB.

Run the full test suites before opening a PR:

```bash
# UI, from apps/ui
bun run test

# Python (API + worker + packages/checks), from repo root
pytest -q
```

### Coverage — enforced in CI

CI enforces two coverage gates, both self-hosted (no external service):

1. **Global floor** — a regression guard, not a target. Overall coverage can't drop below the last-measured baseline (currently ~85% Python, ~21% UI — the UI number is low because most `app/**` page components aren't unit-tested yet, not because the gate is lenient). This just stops things from getting worse.
2. **Diff coverage** — the real gate. New or changed lines in your PR must be covered by a test (currently `--fail-under=90`), checked against `upstream/main` via [`diff-cover`](https://github.com/Bachmann1234/diff-cover). This is what actually enforces the rule above ("bug-fix PRs must include a regression test") — it will fail your PR if you touch a line with no test exercising it, regardless of the file's pre-existing coverage.

Check both locally before opening a PR:

```bash
# Python — from repo root, with a migrated Postgres and a Redis running (see "set up" above)
pytest -q --cov=apps/api/src --cov=apps/worker/src --cov=packages/checks/src --cov-report=xml --cov-report=term
diff-cover coverage.xml --compare-branch=upstream/main --fail-under=90

# UI — from apps/ui
bun run test:coverage
# diff-cover needs lcov.info's paths to be repo-root-relative (vitest emits them relative
# to apps/ui); rewrite them and run from the repo root:
cd .. && sed -E 's#^SF:(.*)$#SF:apps/ui/\1#' apps/ui/coverage/lcov.info | tr '\134' '/' > apps/ui/coverage/lcov-root-relative.info
diff-cover apps/ui/coverage/lcov-root-relative.info --compare-branch=upstream/main --fail-under=90
```

`pip install diff-cover` if you don't have it (it's in `requirements-test.txt` already for the Python side).

## Checks to run before opening a PR

These mirror all nine jobs in [`.github/workflows/ci.yml`](.github/workflows/ci.yml) (`commits`, `scripts`, `ui`, `python`, `worker-grants`, `docker`, `backup-restore`, `e2e`, and PR-only `upgrade`).

### Commit messages & workflow scripts

CI's `Commit Messages (Conventional Commits)` job lints every commit in a pull request, and `Workflow Scripts Test` runs the Node test suite for `.github/scripts/`:

```bash
npx --no -- commitlint --from origin/main --to HEAD --verbose
node --test .github/scripts/*.test.js
```

### UI (`UI Typecheck + Test + Build`)

```bash
cd apps/ui
bun install --frozen-lockfile
bun run typecheck
bun run lint
bun run test:coverage
bun run build
```

(`bun run check` runs typecheck, lint, and build together — but not tests; run those separately. See [Coverage](#coverage--enforced-in-ci) above for the `diff-cover --fail-under=90` check CI also runs.)

### Python (`Python Tests + Compile` and `Worker role grants`)

```bash
python -m pip install --upgrade pip
python -m pip install -r apps/api/requirements.txt
python -m pip install -r apps/worker/requirements.txt
python -m pip install -e packages/checks
python -m pip install -r requirements-test.txt
ruff check .

# Migrations, against a DISPOSABLE Postgres database as the superuser: `downgrade base` drops every table
# (jobs, audit_logs, ...) and the upgrade does not restore rows, so never point this at your dev data.
# e.g. create a scratch DB (`createdb clevis_migcheck`) and set DATABASE_URL to it for this block only.
cd apps/api
python -m alembic upgrade head
python -m alembic check          # fails on model / migration drift
python -m alembic downgrade base # every downgrade() must still run ...
python -m alembic upgrade head   # ... and bring the schema back identical
python -m alembic check
cd ../..

# CI runs `provision_db_roles` twice (proving idempotence) and runs the main test suite as the non-superuser
# `clevis_api` role so a missing table grant or RLS regression fails immediately:
DATABASE_URL=postgresql+psycopg://<DB_USER>:<DB_PASSWORD>@localhost:5432/<DB_NAME>   API_DB_PASSWORD=<API_DB_PASSWORD> WORKER_DB_PASSWORD=<WORKER_DB_PASSWORD>   sh -c 'cd apps/api && python -m src.cli.provision_db_roles && python -m src.cli.provision_db_roles'
DATABASE_URL=postgresql+psycopg://clevis_api:<API_DB_PASSWORD>@localhost:5432/<DB_NAME>   TEST_OWNER_DATABASE_URL=postgresql+psycopg://<DB_USER>:<DB_PASSWORD>@localhost:5432/<DB_NAME>   python -m pytest -q --cov=apps/api/src --cov=apps/worker/src --cov=packages/checks/src --cov-report=xml --cov-report=term --cov-fail-under=85

# One RLS guard test needs superuser `CREATE ROLE` and skips under `clevis_api`, so CI runs it separately as superuser:
DATABASE_URL=postgresql+psycopg://<DB_USER>:<DB_PASSWORD>@localhost:5432/<DB_NAME>   python -m pytest -q -rs "apps/api/tests/test_api_tokens.py::test_a_non_owner_session_cannot_unlock_api_tokens_by_setting_the_old_lookup_flag"

# CI's separate `Worker role grants` job checks every SQL statement in `apps/worker/src` against `clevis_worker`:
DATABASE_URL=postgresql+psycopg://clevis_worker:<WORKER_DB_PASSWORD>@localhost:5432/<DB_NAME>   python -m pytest -q apps/worker/tests/test_worker_grants.py

python -m compileall apps/api/src apps/worker/src
```

(CI also enforces `diff-cover coverage.xml --compare-branch=origin/main --fail-under=90` on new/changed Python lines — see [Coverage](#coverage--enforced-in-ci).)

### Docker images (`Docker Build Verification`)

CI's `Docker Build Verification` job exercises the README Quickstart zero-config path using **`docker-compose.local.yml`** (not `docker-compose.ci.yml`, which is used by `E2E Tests` below): it copies `.env.example` to `.env`, sets `DB_USER`, `DB_PASSWORD`, `DB_NAME`, and `REDIS_PASSWORD` while leaving `JOB_SECRET_KEY` and `AUTH_SECRET` empty so `init-secrets` generates them onto named volumes, and runs `--wait` until every service's healthcheck (`api` `/healthz`, `worker` heartbeat files, `ui` `/api/health`) reports healthy. It then restarts the stack with **`docker-compose.hardened.yml`** to verify read-only root filesystems and confirm `ui` cannot resolve `db` or `redis` on the isolated backend network. If you change a `Dockerfile`, `entrypoint.sh`, `.env.example`, or a Compose file, run the equivalent locally (using a disposable `.env` and volumes):

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build -d --wait
docker compose -f docker-compose.yml -f docker-compose.local.yml exec -T api test -s /run/clevis/job/job_secret
docker compose -f docker-compose.yml -f docker-compose.local.yml exec -T api test -s /run/clevis/auth/auth_secret
docker compose -f docker-compose.yml -f docker-compose.local.yml down -v

docker compose -f docker-compose.yml -f docker-compose.hardened.yml -f docker-compose.local.yml up -d --wait
docker compose -f docker-compose.yml -f docker-compose.hardened.yml -f docker-compose.local.yml down -v
```

### Backup & restore (`Backup and restore`)

If you touch `scripts/backup.sh`, `scripts/restore.sh`, `init-secrets`, database roles, or Compose volume definitions, CI's `Backup and restore` job tests backing up and restoring a disposable `COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml` stack (`init-secrets` + `db`): verifying `0600` archive permissions, refusal to overwrite an already-populated database, full `docker compose down -v` + `sh scripts/restore.sh <archive>` recovery of rows and generated secrets, and database-only restore when secret files in the archive appear in a different tar member order:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml docker compose up init-secrets
COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml docker compose up -d --wait db
COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml sh scripts/backup.sh /tmp/clevis-backups
COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml docker compose down -v
COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml sh scripts/restore.sh /tmp/clevis-backups/*.tgz
COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml docker compose down -v
```

### Migration freeze & upgrade (`Upgrade from base branch`)

On every pull request, CI's `Upgrade from base branch` job runs two scripts against the base branch (`HEAD^1` in CI; compare against `origin/main` locally):

1. `sh .github/scripts/check-frozen-migrations.sh origin/main` — fails if any pre-existing file under `apps/api/alembic/versions/` was modified or deleted (new migrations must be added as new files).
2. `sh .github/scripts/upgrade-test.sh origin/main` — boots a populated base-branch deployment in Docker and upgrades it in place on the same volumes to the PR's code (typically run in CI or inside a disposable local Docker environment when testing migrations/entrypoint changes).

### E2E tests (`E2E Tests`)

Auth-flow critical paths (login, GitHub OAuth error redirect, logout, mid-session 401 handling), the Settings GitHub App install surface, and the Security-scan happy/error paths are covered by Playwright tests in `apps/ui/e2e/`, run against the **full docker-compose stack** — the real Docker images, not app code in isolation, so this catches deployment-shaped bugs unit tests can't (it's the same infra that would have caught the worker `packages/checks` gap). CI runs this as a required check (`E2E Tests`).

Security-scan and org-connection specs that need a live GitHub org use Playwright route mocks against the API host — CI has no real App installation, but the browser still exercises the full UI → API client → render path.

Run locally, from the **repository root**:

```bash
# ⚠️ Uses whatever DB_USER/DB_PASSWORD is in your .env. If you use dummy/different
# credentials than your normal local dev .env, the Postgres volume gets initialized with
# those on first run — Postgres only sets the password at first init, so switching .env
# credentials afterward will fail with "password authentication failed". If that happens,
# `docker volume rm clevis_pgdata` to force a clean re-init (you'll lose local dev DB data).
docker compose -f docker-compose.yml -f docker-compose.ci.yml up --build -d

# Wait for both to respond (compose healthchecks cover db/api; poll ui yourself):
curl http://localhost:8080/healthz
curl http://localhost:3000/login

cd apps/ui
bunx playwright install --with-deps chromium   # one-time, or after a Playwright version bump
E2E_BASE_URL=http://localhost:3000 E2E_API_BASE=http://localhost:8080 bun run test:e2e
```

**CORS note:** the API's `CORS_ORIGINS` defaults to `["http://localhost:3000"]`. If you publish the UI on a different local port (e.g. to avoid clashing with another process already on 3000), add a matching `CORS_ORIGINS=["http://localhost:<port>"]` to `.env` and restart the `api` container — otherwise the browser's `fetch` calls fail with a generic "Failed to fetch" (a CORS rejection, not a real app or network error, but that's all the browser reports).

Tear down afterward with `docker compose -f docker-compose.yml -f docker-compose.ci.yml down` (add `-v` only if you want to wipe the DB volume too).

`docker-compose.ci.yml` is a CI-only override — the base `docker-compose.yml` deliberately has no host port bindings (Traefik-only, production security posture), so this override publishes `api:8080` and `ui:3000` to the runner for Playwright to reach.

## Contributing with an AI agent

AI coding agents are welcome here. In addition to the rules in this file, they follow [AGENTS.md](AGENTS.md); read it before starting, especially its [Guardrails for AI Agents](AGENTS.md#guardrails-for-ai-agents):

- [Guardrail 1: Migrations require deliberate care, never rushed](AGENTS.md#1-migrations-require-deliberate-care-never-rushed)
- [Guardrail 2: Don't fabricate facts](AGENTS.md#2-dont-fabricate-facts)
- [Guardrail 3: Other irreversible actions require explicit confirmation](AGENTS.md#3-other-irreversible-actions-require-explicit-confirmation)
- [Guardrail 4: Don't scope-creep](AGENTS.md#4-dont-scope-creep)
- [Guardrail 5: Complete setup before your first commit or push](AGENTS.md#5-complete-setup-before-your-first-commit-or-push)

Before starting, comment `taking this` on the issue so two agents do not duplicate the work (see [Claiming an issue](#claiming-an-issue)). Small, well-scoped tasks use the [agent task template](.github/ISSUE_TEMPLATE/agent_task.md); if a task needs a migration, a secret, or an architectural decision, stop and comment on the issue instead of widening the scope.

**Never bypass hooks.** AI agents must not commit with `--no-verify`, set `HUSKY=0`, or edit `.husky/`. The `--no-verify` exception in [Git hooks (Husky)](#git-hooks-husky) does not apply to agents: before your first commit, run [Initial setup](#initial-setup) (its root `npm ci` registers the hooks) and complete the one-time setup in [guardrail 5](AGENTS.md#5-complete-setup-before-your-first-commit-or-push), including a filled-in `.env` and a reachable Postgres before your first push; fix a failing hook instead of skipping it.

In the PR description, give a detailed explanation of what changed and why, for every change included, and follow the [AI Attribution Policy](AGENTS.md#ai-attribution-policy). Run the verify command from the issue and paste its output into the PR description.

## Claiming an issue

Comment `taking this` (or say in your own words that you want the issue) and `github-actions[bot]` assigns it to you (`.github/workflows/claim.yml`). It also reads a newly opened issue that says you want to do it. It does not assign an issue that someone else holds, or that has an open PR which would close it and was updated in the last 14 days or is waiting for review, and you can hold at most 5 issues without a PR.

Design and tracker issues (titled `design:`, `tracker:` or `question:`, or labeled `question`) need the maintainer's approval first. The bot does not assign them and suggests open `help wanted` issues instead.

- Open a PR that references the issue within 10 days. You get a reminder on day 7, and on day 10 without a PR you are unassigned. If your PR is closed without merging, the 10 days start again. If your open PR has no activity for 14 days and no review is pending, you get a reminder and are unassigned 7 days later. After the maintainer reviews, re-request a review once you have addressed it.
- Once an issue has been released from you, by `/drop` or for inactivity, the bot does not give it to you again; ask the maintainer.
- Comment `/drop` or `unassign me` to release the issue.
- The owner and collaborators are not limited or expired. Maintainers can add the `keep-claim` label to work that is legitimately slow.
- Comments that contain a claim or release word are sent to Google's Gemini API (free tier, where Google may use them to improve its products) to judge them and word the reply. The repository secret `GEMINI_API_KEY` enables this; without it, fixed patterns and replies are used.

## Pull requests

If a check fails, `github-actions[bot]` comments on your pull request with the failing checks and how to reproduce them.

- Open a PR against the branch your maintainers use as the integration target (often `main`).
- Keep changes focused; unrelated drive-by refactors make review harder.
- Ensure all CI jobs pass (commits, UI, Python, Docker build + smoke-test, E2E).
- Bug-fix PRs should include a regression test — see [Testing](#testing) above.

## Security and configuration

- Do not commit secrets. Use `.env` locally (see `.env.example` and the main README for self-host setup).
- If you change ignore rules, remember that a bare `lib/` entry in `.gitignore` ignores **every** `lib` directory in the tree; root-only patterns like `/lib/` avoid accidentally excluding app code (for example under `apps/ui/lib`).

## Thank-you comment

When a PR from a non-maintainer is merged, `github-actions[bot]` may post a short thank-you comment (`.github/workflows/thank-contributor.yml`). Add the `skip-thanks` label to a PR to opt out. The workflow uses `pull_request_target`, so PRs from forks get the comment too.

## Questions

If something in this doc is outdated or unclear, opening an issue or a small doc-fix PR is welcome.
