"""Periodic invitation-reminder sweep, wired via sweep_loop.run_sweep_loop. Started from src.main's lifespan.
Fixed hourly cadence (not a config key): a reminder goes out within the hour of entering its 24 h window."""

from src.services.invitation_reminder_sweep import run_invitation_reminder_sweep
from src.services.sweep_loop import run_sweep_loop

_POLL_SECONDS = 3_600


async def invitation_reminder_loop() -> None:
    await run_sweep_loop(
        label="invitation-reminder",
        sweep_fn=run_invitation_reminder_sweep,
        config_key="invitation_reminder_poll_seconds",
        default_seconds=_POLL_SECONDS,
        min_seconds=_POLL_SECONDS,
        max_seconds=_POLL_SECONDS,
    )
