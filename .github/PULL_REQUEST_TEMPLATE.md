## Summary

<!-- What does this PR change, and why? -->

Closes #<!-- issue number, if any -->

## Checks

Mirrors [`.github/workflows/ci.yml`](.github/workflows/ci.yml) — see [CONTRIBUTING.md](../CONTRIBUTING.md) for full commands.

- [ ] `node --test .github/scripts/*.test.js` (if `.github/scripts/` or workflows changed)
- [ ] `cd apps/ui && bun run typecheck && bun run lint && bun run test:coverage && bun run build` + UI `diff-cover` (if UI changed)
- [ ] `ruff check .`, relevant `pytest` tests (including `apps/worker/tests/test_worker_grants.py` for worker SQL), Python `diff-cover`, and `python -m compileall apps/api/src apps/worker/src` (if API/worker/`packages/checks` changed)
- [ ] `sh .github/scripts/check-frozen-migrations.sh origin/main` (if migrations touched; CI also runs `upgrade-test.sh` from the base branch)
- [ ] Docker stack (`docker-compose.local.yml` + `docker-compose.hardened.yml`), `scripts/backup.sh` / `scripts/restore.sh`, and/or Playwright E2E (`docker-compose.ci.yml` + `bun run test:e2e`) still pass (if `Dockerfile`, Compose, `.env.example`, entrypoints, or backup scripts changed)
- [ ] Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/)
