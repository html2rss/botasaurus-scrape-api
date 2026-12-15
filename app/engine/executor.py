"""Per-attempt execution port behind the browser tier.

The attempt loop in ``browser_tier`` owns policy (escalation, budgets, egress
verdicts, error envelopes). An ``AttemptExecutor`` only performs one attempt
and reports what it saw. Executors take the ``WorkLease`` at construction and
record phase timings themselves, so a remote executor may call
``lease.record`` with measured durations instead of ``lease.timed``.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from app.engine.driver_protocol import DriverProtocol
from app.engine.strategies import (
    apply_scrolling,
    harvest_xhr,
    navigate,
    wait_for_readiness,
)
from app.engine.work_lease import WorkLease
from app.infra.cookies import driver_cookies
from app.infra.detector import ChallengeAssessment, ChallengeDetector
from app.infra.metadata import MetadataResult, resolve_metadata
from app.infra.xhr_collector import XhrCollector
from app.schemas.enums import NavigationMode, WallPhase
from app.schemas.request import ScrapeRequest
from app.schemas.response import ScrapeError, XhrResponse
from app.security.egress_proxy import driver_listener


@dataclass(frozen=True, slots=True)
class AttemptResult:
    """What one attempt observed; the loop decides what it means.

    Exactly one outcome is set, checked at construction: ``blocked`` (egress
    verdict from the loop's own check), ``exc`` (the attempt raised; the loop
    derives timeout vs navigation from it), ``mid_wait`` (challenge seen while
    waiting), or the settled page (``meta`` with its ``assessment``, plus
    ``html``, ``xhr``, ``cookies``).
    """

    blocked: ScrapeError | None = None
    exc: Exception | None = None
    mid_wait: ChallengeAssessment | None = None
    html: str = ""
    meta: MetadataResult | None = None
    assessment: ChallengeAssessment | None = None
    xhr: list[XhrResponse] = field(default_factory=list[XhrResponse])
    cookies: dict[str, str] = field(default_factory=dict[str, str])
    # Set with ``exc`` when more attempts against this engine cannot help.
    terminal: bool = False

    def __post_init__(self) -> None:
        settled = self.meta is not None
        if settled != (self.assessment is not None):
            raise ValueError("a settled attempt needs both meta and assessment")
        outcomes = [self.blocked, self.exc, self.mid_wait, self.meta]
        if sum(outcome is not None for outcome in outcomes) != 1:
            raise ValueError("an attempt result carries exactly one outcome")


class AttemptExecutor(Protocol):
    """One engine's way of running a single navigation attempt.

    The attempt loop owns policy; an executor owns the driver (or sidecar) and
    the per-attempt state it needs. It is built with the ``WorkLease`` and
    records phase timings itself: a local executor wraps work in
    ``lease.timed``, a remote one calls ``lease.record`` with the durations the
    sidecar measured.
    """

    def begin_attempt(self) -> None:
        """Reset per-attempt state (captured responses, refused-request blocks)."""
        ...

    def run(
        self,
        strategy: NavigationMode,
        budget_seconds: int,
        *,
        defers_bypass: Callable[[ChallengeAssessment], bool],
        egress_check: Callable[[], ScrapeError | None],
    ) -> AttemptResult:
        """Run one attempt. Never raises for attempt failures; sets ``exc``.

        ``egress_check`` and ``defers_bypass`` are local-only hooks. A remote
        executor may ignore both: egress is network-enforced there and the loop
        re-checks it before escalating or succeeding, and the sidecar has no
        in-page bypass. A remote executor maps its wire error kind onto the
        existing exception types (timeout vs navigation) so
        ``is_timeout_exception`` keeps working.
        """
        ...

    def inspect_failure(self) -> ChallengeAssessment | None:
        """Best-effort assessment of the surface after a failed attempt."""
        ...

    def egress_block_reason(self) -> str | None:
        """Reason a hop of the main-frame navigation chain was refused, if any."""
        ...

    def close(self) -> None:
        """Release what the executor owns beyond the driver; idempotent."""
        ...


class BotasaurusAttemptExecutor:
    """Today's per-attempt navigate / wait / settle / harvest over a CDP driver."""

    def __init__(
        self,
        driver: DriverProtocol,
        collector: XhrCollector,
        lease: WorkLease,
        payload: ScrapeRequest,
    ) -> None:
        self._driver = driver
        self._collector = collector
        self._lease = lease
        self._payload = payload
        self._target_url = str(payload.url)
        self._listener = driver_listener(driver)
        if self._listener is not None:
            # A warm spare's listener was built outside this request's context.
            self._listener.attach_request()

    def begin_attempt(self) -> None:
        # Blocks are attributed per attempt: an earlier attempt's refused
        # sub-request must not turn a later failure into an SSRF error.
        if self._listener is not None:
            self._listener.clear_blocked()
        self._collector.reset()

    def close(self) -> None:
        # The session owns the driver and its listener.
        return None

    def egress_block_reason(self) -> str | None:
        if self._listener is None:
            return None
        return self._listener.main_frame_block(self._collector.main_frame_hosts)

    def run(
        self,
        strategy: NavigationMode,
        budget_seconds: int,
        *,
        defers_bypass: Callable[[ChallengeAssessment], bool],
        egress_check: Callable[[], ScrapeError | None],
    ) -> AttemptResult:
        driver, lease, payload = self._driver, self._lease, self._payload
        try:
            navigate_phase = (
                WallPhase.BYPASS
                if strategy is NavigationMode.GOOGLE_GET_BYPASS
                else WallPhase.NAVIGATE
            )
            with lease.timed(navigate_phase):
                navigate(driver, self._target_url, strategy, budget_seconds)
            if (blocked := egress_check()) is not None:
                return AttemptResult(blocked=blocked)
            with lease.timed(WallPhase.WAIT):
                mid_wait = wait_for_readiness(
                    driver,
                    selector=payload.wait_for_selector,
                    timeout_seconds=min(payload.wait_timeout_seconds, budget_seconds),
                )
            if mid_wait is not None:
                return AttemptResult(mid_wait=mid_wait)
            if payload.scroll:
                apply_scrolling(driver)
            html, meta, assessment, xhr = self._settle(defers_bypass)
            return AttemptResult(
                html=html,
                meta=meta,
                assessment=assessment,
                xhr=xhr,
                cookies=driver_cookies(driver, self._target_url, meta.final_url),
            )
        except Exception as exc:
            return AttemptResult(exc=exc)

    def inspect_failure(self) -> ChallengeAssessment | None:
        # Lean path only: html + captured document response + driver signals.
        # Skips anything that can stall on a hung page.
        try:
            document = self._collector.document
            return ChallengeDetector.detect(
                self._driver.page_html or "",
                document.status_code if document else None,
                driver=self._driver,
                headers=document.headers if document else None,
            )
        except Exception:
            return None

    def _page_state(self) -> tuple[str, MetadataResult, ChallengeAssessment]:
        with self._lease.timed(WallPhase.HARVEST):
            html = self._driver.page_html or ""
            meta = resolve_metadata(
                self._collector.document, self._driver.current_url, self._target_url
            )
            assessment = ChallengeDetector.detect(
                html, meta.status_code, driver=self._driver, headers=meta.headers
            )
        return html, meta, assessment

    def _settle(
        self, defers_bypass: Callable[[ChallengeAssessment], bool]
    ) -> tuple[str, MetadataResult, ChallengeAssessment, list[XhrResponse]]:
        """Collect final page state, attempting one Cloudflare bypass on challenges.

        Challenges the loop will hand to the bypass strategy skip the in-page
        bypass, so one attempt never pays for two. XHR harvest runs exactly once
        per attempt, after any bypass.
        """
        html, meta, assessment = self._page_state()
        if assessment.is_clean or defers_bypass(assessment):
            with self._lease.timed(WallPhase.HARVEST):
                return (
                    html,
                    meta,
                    assessment,
                    harvest_xhr(self._collector, self._driver),
                )
        with self._lease.timed(WallPhase.BYPASS):
            self._driver.detect_and_bypass_cloudflare()
        with self._lease.timed(WallPhase.HARVEST):
            xhr = harvest_xhr(self._collector, self._driver)
        html, meta, assessment = self._page_state()
        return html, meta, assessment, xhr
