"""Independent membership and repository visibility sweeps, wired via sweep_loop.run_sweep_loop. Started from src.main's lifespan.
Fixed 5-minute cadence (not a config key): an access change reaches chat within minutes."""

from functools import partial
from threading import Event

from src.services.membership_alert_sweep import run_membership_alert_sweep, run_repository_alert_sweep
from src.services.sweep_loop import run_sweep_loop

_POLL_SECONDS = 300


async def membership_alert_loop() -> None:
    await run_sweep_loop(
        label="membership-alert",
        sweep_fn=run_membership_alert_sweep,
        config_key="membership_alert_poll_seconds",
        default_seconds=_POLL_SECONDS,
        min_seconds=_POLL_SECONDS,
        max_seconds=_POLL_SECONDS,
    )


async def repository_alert_loop() -> None:
    # Cancelling asyncio.to_thread does not stop an in-flight delivery. Give this
    # loop its own signal so a replacement loop cannot restart the old worker.
    stop = Event()
    try:
        await run_sweep_loop(
            label="repository-alert",
            sweep_fn=partial(run_repository_alert_sweep, stop=stop),
            config_key="repository_alert_poll_seconds",
            default_seconds=_POLL_SECONDS,
            min_seconds=_POLL_SECONDS,
            max_seconds=_POLL_SECONDS,
        )
    finally:
        stop.set()
