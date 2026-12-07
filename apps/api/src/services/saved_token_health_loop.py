"""Periodic saved-token health sweep, wired via sweep_loop.run_sweep_loop and started from src.main's lifespan.
Fixed six-hourly cadence (not a config key): the point is a warning days before a token dies, and there are only a
handful of saved tokens, so this stays far below GitHub's rate limits."""

from src.services.saved_token_health import run_saved_token_health_sweep
from src.services.sweep_loop import run_sweep_loop

_POLL_SECONDS = 21_600


async def saved_token_health_loop() -> None:
    await run_sweep_loop(
        label="saved-token-health",
        sweep_fn=run_saved_token_health_sweep,
        config_key="saved_token_health_poll_seconds",
        default_seconds=_POLL_SECONDS,
        min_seconds=_POLL_SECONDS,
        max_seconds=_POLL_SECONDS,
    )
