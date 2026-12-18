"""Periodic repo-owner sync, wired via sweep_loop.run_sweep_loop and started from src.main's lifespan. Fixed hourly
cadence (not a config key): each tick reads a bounded batch of repositories per org, so a large org fills in over a day."""

from src.services.repo_owner_sweep import run_repo_owner_sweep
from src.services.sweep_loop import run_sweep_loop

_POLL_SECONDS = 3_600


async def repo_owner_loop() -> None:
    await run_sweep_loop(
        label="repo-owner",
        sweep_fn=run_repo_owner_sweep,
        config_key="repo_owner_poll_seconds",
        default_seconds=_POLL_SECONDS,
        min_seconds=_POLL_SECONDS,
        max_seconds=_POLL_SECONDS,
    )
