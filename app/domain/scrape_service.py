"""Scrape request orchestration between HTTP boundary and execution engine."""

import contextvars
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any

from app.config import Settings
from app.engine import ScraperEngine
from app.engine.budget import elapsed_ms
from app.engine.work_lease import HostConcurrencyGate, LeaseSnapshot, WorkLease
from app.exceptions import RequestIdCollisionError
from app.infra.detector import describe_challenge
from app.infra.ops_telemetry import emit_terminal_telemetry, is_service_side_failure
from app.infra.request_id import resolve_request_id
from app.logging_config import get_logger, log_event, request_log_context
from app.schemas.enums import ErrorCategory
from app.schemas.request import ScrapeRequest
from app.schemas.response import (
    ScrapeDiagnostics,
    ScrapeError,
    ScrapeSuccess,
    validation_error,
)
from app.security import UrlGuard, ValidationResult

logger = get_logger()


@dataclass(frozen=True, slots=True)
class ScrapeOutcome:
    body: ScrapeSuccess | ScrapeError
    status_code: int


def _outcome_and_level(body: ScrapeSuccess | ScrapeError) -> tuple[str, int]:
    """``outcome`` label and log level: INFO ok, WARNING target-side, ERROR service-side."""
    if isinstance(body, ScrapeSuccess):
        return "ok", logging.INFO
    if is_service_side_failure(body):
        return body.error_category.value, logging.ERROR
    if body.error_category == ErrorCategory.VALIDATION:
        return body.error_category.value, logging.INFO
    return body.error_category.value, logging.WARNING


def _caller_label(caller: str | None) -> str | None:
    """Log-safe caller label; sanitized here so a label can never fail a scrape."""
    if caller is None:
        return None
    label = re.sub(r"[^a-z0-9_.:/-]", "", caller.lower())[:64]
    return label.lstrip("_.:/-") or None


def _emit_scrape_finished(
    *,
    payload: ScrapeRequest,
    host: str,
    body: ScrapeSuccess | ScrapeError,
    status_code: int,
    snapshot: LeaseSnapshot,
    started_monotonic: float,
) -> None:
    """One terminal log event per admitted scrape (replaces scrape_timeout/complete)."""
    diagnostics = body.diagnostics
    error_category = (
        body.error_category.value if isinstance(body, ScrapeError) else None
    )
    timeout_phase = (
        diagnostics.timeout_phase.value
        if diagnostics.timeout_phase is not None
        else None
    )
    tier = (
        diagnostics.execution_tier.value
        if diagnostics.execution_tier is not None
        else None
    )
    outcome, level = _outcome_and_level(body)
    challenge = diagnostics.challenge
    vendor, signal = describe_challenge(
        challenge.marker if challenge else None,
        blocked=bool(challenge and challenge.blocked),
    )
    arm_fields: dict[str, Any] = {}
    for prefix, arm in zip(("engine", "fallback"), snapshot.arms, strict=False):
        arm_fields[f"{prefix}_outcome"] = arm.outcome
        arm_fields[f"{prefix}_ms"] = arm.ms
        if arm.outcome != "ok":
            arm_fields[f"{prefix}_error_category"] = arm.outcome
    if len(snapshot.arms) > 1:
        arm_fields["fallback_engine"] = snapshot.arms[1].engine.value
    phase_fields: dict[str, Any] = {
        f"{phase.value}_ms": ms for phase, ms in snapshot.phase_ms.items()
    }
    log_event(
        logger,
        level,
        "scrape_finished",
        request_id=diagnostics.request_id,
        host=host,
        execution_mode=payload.execution_mode.value,
        navigation_mode=payload.navigation_mode.value,
        tier=tier,
        strategy_used=(
            strategy.value
            if (strategy := diagnostics.strategy_used or snapshot.strategy_used)
            else None
        ),
        caller=_caller_label(payload.caller),
        status=status_code,
        outcome=outcome,
        error_category=error_category,
        timeout_phase=timeout_phase,
        attempts=diagnostics.attempts,
        warm_hit=snapshot.warm_hit,
        engine=snapshot.engine,
        cookies_sent=bool(payload.cookies),
        proxy_configured=bool(payload.proxy),
        marker=challenge.marker if challenge else None,
        vendor=vendor if error_category == ErrorCategory.CHALLENGE_BLOCK else None,
        signal=signal if error_category == ErrorCategory.CHALLENGE_BLOCK else None,
        render_ms=diagnostics.render_ms,
        duration_ms=elapsed_ms(started_monotonic),
        **arm_fields,
        **phase_fields,
    )


def _engine_status(result: ScrapeSuccess | ScrapeError) -> int:
    """HTTP status for an engine result.

    The engine's only ``validation`` error is the egress guard refusing the
    page's own navigation, which is the same SSRF contract as the pre-check.
    """
    if isinstance(result, ScrapeSuccess):
        return 200
    return 403 if result.error_category == ErrorCategory.VALIDATION else 502


def _finish_outcome(
    *,
    payload: ScrapeRequest,
    host: str,
    body: ScrapeSuccess | ScrapeError,
    status_code: int,
    lease: WorkLease,
    started_monotonic: float,
) -> ScrapeOutcome:
    """Shared terminal path: lease snapshot, ops telemetry, scrape_finished, outcome."""
    snapshot = lease.snapshot()
    if isinstance(body, ScrapeError):
        emit_terminal_telemetry(
            body,
            http_status=status_code,
            warm_hit=snapshot.warm_hit,
        )
    _emit_scrape_finished(
        payload=payload,
        host=host,
        body=body,
        status_code=status_code,
        snapshot=snapshot,
        started_monotonic=started_monotonic,
    )
    return ScrapeOutcome(body=body, status_code=status_code)


def _log_rejected(reason: str, status_code: int) -> None:
    """Guard rejections never reach the engine; keep them countable."""
    log_event(
        logger,
        logging.WARNING if reason in {"ssrf", "proxy"} else logging.INFO,
        "scrape_rejected",
        reason=reason,
        status=status_code,
    )


class ScrapeService:
    """Owns request-id resolution, URL guardrails, WorkLease execution, status mapping."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: ScraperEngine,
        executor: ThreadPoolExecutor,
        host_gate: HostConcurrencyGate | None = None,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.executor = executor
        self.host_gate = host_gate or HostConcurrencyGate(settings.scrape_max_per_host)

    async def process(
        self,
        payload: ScrapeRequest,
        *,
        inbound_request_id: str | None = None,
    ) -> ScrapeOutcome:
        """Resolve the request id, enforce SSRF guardrails, then execute."""
        target_url = str(payload.url)
        host = payload.url.host
        request_id = resolve_request_id(inbound_request_id, host=host)
        with request_log_context(request_id=request_id, host=host or ""):
            blocked = self._guard_outcome(payload, target_url, request_id=request_id)
            if blocked is not None:
                return blocked
            return await self._run(payload, request_id=request_id)

    def _guard_outcome(
        self,
        payload: ScrapeRequest,
        target_url: str,
        *,
        request_id: str,
    ) -> ScrapeOutcome | None:
        target_validation = UrlGuard.validate(target_url)
        if not target_validation.is_allowed:
            _log_rejected(
                "ssrf" if target_validation.status_code == 403 else "resolution",
                target_validation.status_code,
            )
            return self._validation_outcome(
                target_url,
                target_validation,
                request_id=request_id,
                default_message="Target URL is blocked",
            )
        if payload.proxy:
            proxy_validation = UrlGuard.validate_proxy(str(payload.proxy))
            if not proxy_validation.is_allowed:
                _log_rejected("proxy", proxy_validation.status_code)
                return self._validation_outcome(
                    target_url,
                    proxy_validation,
                    request_id=request_id,
                    default_message="Proxy URL is invalid or blocked",
                )
        return None

    @staticmethod
    def _validation_outcome(
        url: str,
        validation: ValidationResult,
        *,
        request_id: str,
        default_message: str,
    ) -> ScrapeOutcome:
        return ScrapeOutcome(
            body=validation_error(
                url,
                validation.error_message or default_message,
                request_id=request_id,
            ),
            status_code=validation.status_code,
        )

    async def _run(
        self,
        payload: ScrapeRequest,
        *,
        request_id: str,
    ) -> ScrapeOutcome:
        target_url = str(payload.url)
        host = payload.url.host or ""
        lease = WorkLease(
            settings=self.settings,
            executor=self.executor,
            host_gate=self.host_gate,
        )
        started_monotonic = time.monotonic()
        deadline_monotonic = started_monotonic + self.settings.scrape_timeout_seconds

        try:
            result = await lease.run(
                host=host,
                # Worker threads inherit request_id/host log context.
                work=partial(
                    contextvars.copy_context().run,
                    partial(
                        self.engine.execute,
                        payload,
                        deadline_monotonic,
                        request_id=request_id,
                        lease=lease,
                    ),
                ),
            )
        except RequestIdCollisionError:
            return _finish_outcome(
                payload=payload,
                host=host,
                body=ScrapeError(
                    url=target_url,
                    error="Request id collision detected",
                    error_category=ErrorCategory.NAVIGATION_ERROR,
                    diagnostics=ScrapeDiagnostics(
                        request_id=request_id,
                        attempts=0,
                        render_ms=0,
                    ),
                ),
                status_code=502,
                lease=lease,
                started_monotonic=started_monotonic,
            )
        except TimeoutError:
            return _finish_outcome(
                payload=payload,
                host=host,
                body=lease.timeout_error(
                    target_url,
                    request_id=request_id,
                    started_monotonic=started_monotonic,
                ),
                status_code=504,
                lease=lease,
                started_monotonic=started_monotonic,
            )

        return _finish_outcome(
            payload=payload,
            host=host,
            body=result,
            status_code=_engine_status(result),
            lease=lease,
            started_monotonic=started_monotonic,
        )
