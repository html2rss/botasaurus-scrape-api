"""Chromium browser execution tier."""

import errno
import logging
import time
from urllib.parse import urlparse

from app.config import Settings
from app.engine.budget import (
    COLD_BOOT_ALLOWANCE_SECONDS,
    MIN_ESCALATE_REMAINING_SECONDS,
    browser_step_budget_seconds,
    elapsed_ms,
    is_timeout_exception,
    remaining_total_seconds,
)
from app.engine.engines import (
    BrowserEngine,
    RemoteEngine,
    get_engine,
    resolve_engines,
)
from app.engine.envelope import TIMEOUT_ERROR_BY_PHASE, build_error, build_success
from app.engine.executor import AttemptExecutor
from app.engine.session import ScrapeSession
from app.engine.strategies import configure_driver
from app.engine.warm_pool import DriverFingerprint
from app.engine.work_lease import WorkLease
from app.exceptions import BrowserTabUnavailableError
from app.infra.detector import (
    UNREADABLE_SURFACE,
    ChallengeAssessment,
    describe_challenge,
)
from app.infra.runtime_stats import home_is_writable, tmp_free_bytes
from app.logging_config import get_logger, log_event
from app.schemas.enums import (
    ErrorCategory,
    ExecutionTier,
    NavigationMode,
    TimeoutPhase,
    WallPhase,
)
from app.schemas.request import ScrapeRequest
from app.schemas.response import (
    ScrapeError,
    ScrapeSuccess,
    validation_error,
)

logger = get_logger()


def _log_browser_boot_failed(
    *,
    request_id: str,
    warm: bool,
    started_monotonic: float,
    error: object,
) -> None:
    log_event(
        logger,
        logging.WARNING,
        "browser_boot_failed",
        request_id=request_id,
        warm=warm,
        elapsed_ms=elapsed_ms(started_monotonic),
        error=str(error),
        home_writable=home_is_writable(),
        tmp_free_bytes=tmp_free_bytes(),
    )


def _egress_block(
    executor: AttemptExecutor, target_url: str, request_id: str
) -> ScrapeError | None:
    """Map a refused hop of the main-frame navigation chain to the SSRF error."""
    reason = executor.egress_block_reason()
    if reason is None:
        return None
    return validation_error(target_url, reason, request_id=request_id)


def _challenge_block_error(
    target_url: str,
    *,
    request_id: str,
    attempts: int,
    strategy: NavigationMode | None,
    render_ms: int,
    assessment: ChallengeAssessment,
) -> ScrapeError:
    marker = assessment.detected_marker or "unknown"
    return build_error(
        target_url,
        f"Bot challenge detected ({marker})",
        request_id=request_id,
        error_category=ErrorCategory.CHALLENGE_BLOCK,
        attempts=attempts,
        strategy_used=strategy,
        render_ms=render_ms,
        execution_tier=ExecutionTier.BROWSER_DRIVER,
        assessment=assessment,
        timeout_phase=None,
    )


def _escalates_to_bypass(
    assessment: ChallengeAssessment,
    strategy: NavigationMode,
    next_strategy: NavigationMode | None,
    step_budget_left: int,
) -> bool:
    """True when the bypass strategy can act on this challenge and may still run."""
    if (
        next_strategy is not NavigationMode.GOOGLE_GET_BYPASS
        or strategy is NavigationMode.GOOGLE_GET_BYPASS
        or not assessment.challenge_detected
        or step_budget_left <= 0
    ):
        return False
    vendor, signal = describe_challenge(
        assessment.detected_marker, blocked=assessment.blocked_detected
    )
    # The driver signal (vendor unknown) fires on Cloudflare Turnstile pages.
    return vendor == "cloudflare" or signal == "driver"


def _begin_escalation(
    executor: AttemptExecutor,
    target_url: str,
    request_id: str,
    *,
    attempt: int,
    strategy: NavigationMode,
    assessment: ChallengeAssessment,
    step_budget_left: int,
) -> ScrapeError | None:
    """Prepare the bypass attempt; an egress block ends the scrape instead."""
    if (blocked := _egress_block(executor, target_url, request_id)) is not None:
        return blocked
    vendor, signal = describe_challenge(
        assessment.detected_marker, blocked=assessment.blocked_detected
    )
    log_event(
        logger,
        logging.INFO,
        "scrape_challenge_escalated",
        request_id=request_id,
        host=urlparse(target_url).hostname,
        attempt=attempt,
        strategy=strategy.value,
        next_strategy=NavigationMode.GOOGLE_GET_BYPASS.value,
        marker=assessment.detected_marker,
        vendor=vendor,
        signal=signal,
        step_budget_left_s=step_budget_left,
    )
    return None


def _surface_unclean(
    target_url: str,
    *,
    request_id: str,
    attempts: int,
    strategy: NavigationMode,
    started_monotonic: float,
    assessment: ChallengeAssessment,
) -> ScrapeError:
    """Fail closed: surface an unclean assessment as challenge_block.

    The only soft-retry is `_escalates_to_bypass`: a Cloudflare challenge
    (or driver bot signal) escalates to `google_get_bypass` when a next attempt and step budget
    remain. DataDome, unknown vendors, hard blocks, and egress blocks never
    escalate; they end here.
    """
    vendor, signal = describe_challenge(
        assessment.detected_marker, blocked=assessment.blocked_detected
    )
    log_event(
        logger,
        logging.WARNING,
        "scrape_challenge_detected",
        request_id=request_id,
        host=urlparse(target_url).hostname,
        strategy=strategy.value,
        attempt=attempts,
        marker=assessment.detected_marker,
        vendor=vendor,
        signal=signal,
    )
    return _challenge_block_error(
        target_url,
        request_id=request_id,
        attempts=attempts,
        strategy=strategy,
        render_ms=elapsed_ms(started_monotonic),
        assessment=assessment,
    )


def _boot_storage_error(
    target_url: str,
    request_id: str,
    started_monotonic: float,
    exc: OSError,
) -> ScrapeError:
    detail = (
        "Scrape runtime storage full"
        if exc.errno == errno.ENOSPC
        else "Scrape runtime storage unavailable"
    )
    return build_error(
        target_url,
        f"{detail}: {exc}",
        request_id=request_id,
        attempts=0,
        render_ms=elapsed_ms(started_monotonic),
        error_category=ErrorCategory.NAVIGATION_ERROR,
        execution_tier=ExecutionTier.BROWSER_DRIVER,
        timeout_phase=None,
    )


def _tier_exception_error(
    target_url: str,
    *,
    request_id: str,
    attempts: int,
    strategy: NavigationMode | None,
    started_monotonic: float,
    exc: Exception,
    timeout_phase: TimeoutPhase | None,
) -> ScrapeError:
    is_timeout = is_timeout_exception(exc)
    message = (
        TIMEOUT_ERROR_BY_PHASE[timeout_phase]
        if is_timeout and timeout_phase is not None
        else str(exc)
    )
    return build_error(
        target_url,
        message,
        request_id=request_id,
        attempts=attempts,
        strategy_used=strategy,
        render_ms=elapsed_ms(started_monotonic),
        error_category=(
            ErrorCategory.TIMEOUT if is_timeout else ErrorCategory.NAVIGATION_ERROR
        ),
        execution_tier=ExecutionTier.BROWSER_DRIVER,
        timeout_phase=timeout_phase if is_timeout else None,
    )


def _work_budget_timeout(
    target_url: str,
    *,
    request_id: str,
    attempts: int,
    strategy: NavigationMode | None,
    started_monotonic: float,
) -> ScrapeError:
    return build_error(
        target_url,
        TIMEOUT_ERROR_BY_PHASE[TimeoutPhase.WORK],
        request_id=request_id,
        attempts=attempts,
        strategy_used=strategy,
        render_ms=elapsed_ms(started_monotonic),
        error_category=ErrorCategory.TIMEOUT,
        execution_tier=ExecutionTier.BROWSER_DRIVER,
        timeout_phase=TimeoutPhase.WORK,
    )


def _boot_local(
    engine: BrowserEngine,
    payload: ScrapeRequest,
    session: ScrapeSession,
    lease: WorkLease,
    settings: Settings,
    started_monotonic: float,
) -> tuple[AttemptExecutor, float] | ScrapeError:
    """Boot a local driver (warm spare or cold) and wrap it in its executor."""
    target_url = str(payload.url)
    request_id = session.request_id
    fingerprint = DriverFingerprint.from_request(payload, engine.name)
    session.warm_fingerprint = fingerprint
    warm_hit = False
    with lease.timed(WallPhase.BOOT):
        pool = session.engine.warm_pool
        taken = pool.take(fingerprint) if pool is not None else None
        if taken is not None:
            driver, spare_dir = taken
            # Assign immediately so session.__exit__ closes the spare on any raise.
            session.driver = driver
            session.profile_dir = spare_dir
            session.adopted_profile_dir = spare_dir
            try:
                session.prepare_runtime_dir()
            except OSError as exc:
                return _boot_storage_error(
                    target_url, request_id, started_monotonic, exc
                )
            warm_hit = True
        else:
            try:
                session.prepare_profile_dirs()
            except OSError as exc:
                return _boot_storage_error(
                    target_url, request_id, started_monotonic, exc
                )

            if lease.aborted:
                return build_error(
                    target_url,
                    TIMEOUT_ERROR_BY_PHASE[TimeoutPhase.BOOT],
                    request_id=request_id,
                    error_category=ErrorCategory.TIMEOUT,
                    attempts=0,
                    render_ms=elapsed_ms(started_monotonic),
                    execution_tier=ExecutionTier.BROWSER_DRIVER,
                    timeout_phase=TimeoutPhase.BOOT,
                )

            try:
                driver = engine.create_driver(fingerprint, session.profile_dir)
            except Exception as exc:
                _log_browser_boot_failed(
                    request_id=request_id,
                    warm=False,
                    started_monotonic=started_monotonic,
                    error=exc,
                )
                return _tier_exception_error(
                    target_url,
                    request_id=request_id,
                    attempts=0,
                    strategy=None,
                    started_monotonic=started_monotonic,
                    exc=exc,
                    timeout_phase=TimeoutPhase.BOOT,
                )

            session.driver = driver

    session.warm_hit = warm_hit
    lease.set_warm_hit(warm_hit)
    boot_ms = lease.snapshot().phase_ms[WallPhase.BOOT]
    log_event(
        logger,
        logging.INFO,
        "scrape_boot",
        request_id=request_id,
        warm_hit=warm_hit,
        boot_ms=boot_ms,
    )

    collector = engine.new_xhr_collector(target_url)
    driver = session.driver
    assert driver is not None

    try:
        configure_driver(
            driver,
            payload,
            target_url,
            collector=collector,
            timezone=payload.timezone or settings.scrape_default_timezone,
        )
    except BrowserTabUnavailableError as exc:
        # Service-side: the scrape's headers/trackers/timezone cannot be applied.
        log_event(
            logger,
            logging.ERROR,
            "browser_tab_unavailable",
            request_id=request_id,
            warm=warm_hit,
            elapsed_ms=elapsed_ms(started_monotonic),
        )
        return _tier_exception_error(
            target_url,
            request_id=request_id,
            attempts=0,
            strategy=None,
            started_monotonic=started_monotonic,
            exc=exc,
            timeout_phase=None,
        )
    browser_ready_monotonic = time.monotonic()
    executor = engine.new_executor(driver, collector, lease, payload)
    return executor, browser_ready_monotonic


def _boot_remote(
    engine: RemoteEngine,
    payload: ScrapeRequest,
    session: ScrapeSession,
    lease: WorkLease,
    settings: Settings,
    started_monotonic: float,
) -> tuple[AttemptExecutor, float] | ScrapeError:
    """A remote engine has no driver, pool or profile: only its executor boots."""
    with lease.timed(WallPhase.BOOT):
        try:
            executor = engine.new_executor(payload, lease, settings)
        except Exception as exc:
            _log_browser_boot_failed(
                request_id=session.request_id,
                warm=False,
                started_monotonic=started_monotonic,
                error=exc,
            )
            return _tier_exception_error(
                str(payload.url),
                request_id=session.request_id,
                attempts=0,
                strategy=None,
                started_monotonic=started_monotonic,
                exc=exc,
                timeout_phase=TimeoutPhase.BOOT,
            )
    return executor, time.monotonic()


def _boot_executor(
    engine: BrowserEngine | RemoteEngine,
    payload: ScrapeRequest,
    session: ScrapeSession,
    lease: WorkLease,
    settings: Settings,
    started_monotonic: float,
) -> tuple[AttemptExecutor, float] | ScrapeError:
    """The one place the tier tells local-driver engines from remote ones."""
    if isinstance(engine, RemoteEngine):
        return _boot_remote(
            engine, payload, session, lease, settings, started_monotonic
        )
    return _boot_local(engine, payload, session, lease, settings, started_monotonic)


def _run_arm(
    engine: BrowserEngine | RemoteEngine,
    payload: ScrapeRequest,
    session: ScrapeSession,
    started_monotonic: float,
    lease: WorkLease,
    *,
    settings: Settings,
) -> ScrapeSuccess | ScrapeError:
    """Boot one engine and run its strategy loop to a terminal result."""
    target_url = str(payload.url)
    request_id = session.request_id
    lease.mark(
        TimeoutPhase.BOOT,
        execution_tier=ExecutionTier.BROWSER_DRIVER,
    )
    if lease.aborted:
        return build_error(
            target_url,
            TIMEOUT_ERROR_BY_PHASE[TimeoutPhase.BOOT],
            request_id=request_id,
            error_category=ErrorCategory.TIMEOUT,
            attempts=0,
            render_ms=elapsed_ms(started_monotonic),
            execution_tier=ExecutionTier.BROWSER_DRIVER,
            timeout_phase=TimeoutPhase.BOOT,
        )
    strategies = engine.strategies(payload.navigation_mode, payload.max_retries)
    booted = _boot_executor(
        engine, payload, session, lease, settings, started_monotonic
    )
    if isinstance(booted, ScrapeError):
        return booted
    executor, browser_ready_monotonic = booted
    attempts = 0
    try:
        lease.mark(
            TimeoutPhase.WORK,
            execution_tier=ExecutionTier.BROWSER_DRIVER,
        )
        for attempt_index, strategy in enumerate(strategies, start=1):
            attempts = attempt_index
            executor.begin_attempt()
            has_more = attempt_index < len(strategies)
            next_strategy = strategies[attempt_index] if has_more else None
            lease.mark(
                TimeoutPhase.WORK,
                attempts=attempts,
                strategy_used=strategy,
                execution_tier=ExecutionTier.BROWSER_DRIVER,
            )
            step_budget = browser_step_budget_seconds(
                settings, started_monotonic, browser_ready_monotonic
            )
            if step_budget <= 0:
                return _work_budget_timeout(
                    target_url,
                    request_id=request_id,
                    attempts=attempts,
                    strategy=strategy,
                    started_monotonic=started_monotonic,
                )
            result = executor.run(
                strategy,
                step_budget,
                defers_bypass=lambda found, current=strategy, upcoming=next_strategy: (
                    _escalates_to_bypass(
                        found,
                        current,
                        upcoming,
                        browser_step_budget_seconds(
                            settings, started_monotonic, browser_ready_monotonic
                        ),
                    )
                ),
                egress_check=lambda: _egress_block(executor, target_url, request_id),
            )
            if result.blocked is not None:
                return result.blocked
            exc = result.exc
            if exc is not None:
                log_event(
                    logger,
                    logging.WARNING,
                    "scrape_attempt_failed",
                    request_id=request_id,
                    host=urlparse(target_url).hostname,
                    mode=str(payload.navigation_mode),
                    strategy=strategy.value,
                    attempt=attempt_index,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
                if (
                    blocked := _egress_block(executor, target_url, request_id)
                ) is not None:
                    return blocked
                assessment = executor.inspect_failure()
            else:
                assessment = result.mid_wait or result.assessment
                if (
                    (meta := result.meta) is not None
                    and assessment is not None
                    and assessment.is_clean
                ):
                    return build_success(
                        target_url,
                        request_id=request_id,
                        html=result.html,
                        final_url=meta.final_url,
                        status_code=meta.status_code,
                        headers=meta.headers,
                        metadata_error=meta.metadata_error,
                        attempts=attempts,
                        strategy_used=strategy,
                        render_ms=elapsed_ms(started_monotonic),
                        execution_tier=ExecutionTier.BROWSER_DRIVER,
                        assessment=assessment,
                        xhr_responses=result.xhr,
                        cookies=result.cookies,
                    )
            if assessment is not None and not assessment.is_clean:
                step_left = browser_step_budget_seconds(
                    settings, started_monotonic, browser_ready_monotonic
                )
                if _escalates_to_bypass(assessment, strategy, next_strategy, step_left):
                    if (
                        blocked := _begin_escalation(
                            executor,
                            target_url,
                            request_id,
                            attempt=attempts,
                            strategy=strategy,
                            assessment=assessment,
                            step_budget_left=step_left,
                        )
                    ) is not None:
                        return blocked
                    continue
            if exc is None or assessment is None or not assessment.is_clean:
                return _surface_unclean(
                    target_url,
                    request_id=request_id,
                    attempts=attempts,
                    strategy=strategy,
                    started_monotonic=started_monotonic,
                    assessment=assessment or UNREADABLE_SURFACE,
                )
            if has_more and not result.terminal:
                continue
            return _tier_exception_error(
                target_url,
                request_id=request_id,
                attempts=attempts,
                strategy=strategy,
                started_monotonic=started_monotonic,
                exc=exc,
                timeout_phase=TimeoutPhase.WORK if is_timeout_exception(exc) else None,
            )

        return build_error(
            target_url,
            "Scrape failed after all strategy attempts",
            request_id=request_id,
            attempts=attempts,
            strategy_used=strategies[-1] if strategies else None,
            render_ms=elapsed_ms(started_monotonic),
            error_category=ErrorCategory.NAVIGATION_ERROR,
            execution_tier=ExecutionTier.BROWSER_DRIVER,
        )
    finally:
        executor.close()


def _falls_back(result: ScrapeSuccess | ScrapeError | Exception) -> bool:
    """A target-side render failure or an arm crash retries on the next engine.

    Budget exhaustion (timeout) and SSRF verdicts (validation) do not.
    """
    if isinstance(result, Exception):
        return True
    return isinstance(result, ScrapeError) and result.error_category in (
        ErrorCategory.CHALLENGE_BLOCK,
        ErrorCategory.NAVIGATION_ERROR,
    )


def _fallback_floor_seconds(session: ScrapeSession) -> int:
    """Seconds the next arm needs: escalation floor plus a cold boot unless a spare is ready."""
    pool = session.engine.warm_pool
    warm = pool is not None and pool.has_ready_spare()
    return MIN_ESCALATE_REMAINING_SECONDS + (0 if warm else COLD_BOOT_ALLOWANCE_SECONDS)


def run_browser_tier(
    payload: ScrapeRequest,
    session: ScrapeSession,
    started_monotonic: float,
    lease: WorkLease,
    *,
    settings: Settings,
) -> ScrapeSuccess | ScrapeError:
    """Run the engines ``resolve_engines`` picks; a failed first arm may fall back once."""
    engines = resolve_engines(settings, session.request_id)
    previous: ScrapeSuccess | ScrapeError | Exception | None = None
    for index, name in enumerate(engines):
        if previous is not None:
            left = remaining_total_seconds(settings, started_monotonic)
            if not _falls_back(previous) or left < _fallback_floor_seconds(session):
                break
            log_event(
                logger,
                logging.INFO,
                "scrape_engine_fallback",
                request_id=session.request_id,
                host=urlparse(str(payload.url)).hostname,
                from_engine=engines[index - 1].value,
                to_engine=name.value,
                error_category=(
                    "exception"
                    if isinstance(previous, Exception)
                    else previous.error_category.value
                    if isinstance(previous, ScrapeError)
                    else None
                ),
                step_budget_left_s=left,
            )
        if index == 0:
            lease.set_engine(name)
        lease.begin_arm()
        arm_started = time.monotonic()
        try:
            previous = _run_arm(
                get_engine(name),
                payload,
                session,
                started_monotonic,
                lease,
                settings=settings,
            )
        except Exception as exc:
            lease.record_arm(name, "exception", elapsed_ms(arm_started))
            if index == len(engines) - 1:
                raise
            previous = exc
            continue
        lease.record_arm(
            name,
            previous.error_category.value
            if isinstance(previous, ScrapeError)
            else "ok",
            elapsed_ms(arm_started),
        )
    assert previous is not None
    if isinstance(previous, Exception):
        raise previous
    return previous
