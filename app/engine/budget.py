"""Single owner of scrape wall-clock budget math shared across tiers."""

import time

from app.config import Settings

# AUTO→browser escalate only when at least this many seconds remain on the
# total scrape clock (Chromium boot is not free).
MIN_ESCALATE_REMAINING_SECONDS = 8

# Extra seconds the fallback to Botasaurus needs for a cold Chromium boot when
# no warm spare is ready. Covers the observed cold-boot p95/max of about 6.3 s
# (7 days of scrape_finished boot_ms, n=9; p50 2.4 s). Revisit once the canary
# has more samples.
COLD_BOOT_ALLOWANCE_SECONDS = 7

# A page target can appear as a bare Connection before Botasaurus builds its
# Tab (TargetCreated lags Target.getTargets); poll this long, in these steps.
TAB_APPEAR_WAIT_SECONDS = 1.0
TAB_APPEAR_POLL_SECONDS = 0.05


def now_monotonic() -> float:
    return time.monotonic()


def elapsed_ms(started_monotonic: float) -> int:
    return int((time.monotonic() - started_monotonic) * 1000)


def remaining_total_seconds(settings: Settings, started_monotonic: float) -> int:
    return max(
        0,
        int(settings.scrape_timeout_seconds - (time.monotonic() - started_monotonic)),
    )


def remaining_work_seconds(settings: Settings, browser_ready_monotonic: float) -> int:
    return max(
        0,
        int(
            settings.scrape_work_timeout_seconds
            - (time.monotonic() - browser_ready_monotonic)
        ),
    )


def browser_step_budget_seconds(
    settings: Settings, started_monotonic: float, browser_ready_monotonic: float
) -> int:
    return min(
        remaining_total_seconds(settings, started_monotonic),
        remaining_work_seconds(settings, browser_ready_monotonic),
    )


def is_timeout_exception(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    name = exc.__class__.__name__.lower()
    if "timeout" in name:
        return True
    return "timeout" in str(exc).lower()
