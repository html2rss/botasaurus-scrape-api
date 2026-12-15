"""Browser-tier challenge-before-timeout and fail-closed unclean surfaces."""

import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

from app.config import get_settings
from app.engine import ScraperEngine
from app.engine.work_lease import WorkLease
from app.schemas.enums import (
    ErrorCategory,
    ExecutionMode,
    NavigationMode,
    TimeoutPhase,
    WallPhase,
)
from app.schemas.response import ScrapeError, validation_error
from tests.support.factories import scrape_request
from tests.support.fakes import FakeDriver, FakeDriverTab, FakeNetworkResponse


class _DocumentTab(FakeDriverTab):
    """Fires a main-frame document response when the driver navigates."""

    def __init__(self) -> None:
        self.handler: Any = None

    def after_response_received(self, handler: Any, /) -> None:
        self.handler = handler

    def respond(self, status: int, headers: dict[str, str] | None = None) -> None:
        document_type = type("T", (), {"value": "Document"})()
        event = type("E", (), {"loader_id": "L1", "type_": document_type})()
        response = FakeNetworkResponse(
            "https://example.com/",
            status,
            "text/html",
            {"content-type": "text/html", **(headers or {})},
        )
        self.handler("L1", response, event)


class _ScenarioDriver(FakeDriver):
    """Shared navigate counter + optional timeout / HTTP status fixtures."""

    navigate_calls: ClassVar[int] = 0
    page_body: ClassVar[str] = "<html><body>ok</body></html>"
    timeout_on_nav: ClassVar[bool] = False
    http_status: ClassVar[int | None] = None

    def __init__(self, *args: object, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.page_html = type(self).page_body
        self.current_url = "https://example.com/"
        self.document_tab = _DocumentTab()
        self._tab = self.document_tab

    @classmethod
    def reset(cls) -> None:
        cls.navigate_calls = 0

    def _navigate(self) -> None:
        type(self).navigate_calls += 1
        if (status := type(self).http_status) is not None:
            self.document_tab.respond(status)
        if type(self).timeout_on_nav:
            raise TimeoutError("Navigation timeout after 15s")

    def get(self, *_args: object, **_kwargs: Any) -> None:
        self._navigate()

    def google_get(self, *_args: object, **_kwargs: Any) -> None:
        self._navigate()


class _ChallengeHtmlDriver(_ScenarioDriver):
    navigate_calls: ClassVar[int] = 0
    page_body = "<html><title>Just a moment...</title>cf-challenge</html>"
    timeout_on_nav = True


class _CleanTimeoutDriver(_ScenarioDriver):
    page_body = "<html><body><h1>Example Domain</h1></body></html>"
    timeout_on_nav = True


class _HardBlockDriver(_ScenarioDriver):
    navigate_calls: ClassVar[int] = 0
    page_body = "<html><h1>Forbidden</h1></body></html>"
    http_status = 403


class _SoftChallengeDriver(_ScenarioDriver):
    navigate_calls: ClassVar[int] = 0
    page_body = "<html><title>Just a moment...</title>cf-challenge</html>"


class _EscalatingDriver(_ScenarioDriver):
    """Challenge page on google_get; clean page once google_get_bypass runs."""

    navigate_calls: ClassVar[int] = 0
    challenge_html: ClassVar[str] = (
        "<html><title>Just a moment...</title>cf-challenge</html>"
    )
    bypass_calls: ClassVar[int] = 0
    events: ClassVar[list[object]] = []

    @classmethod
    def reset(cls) -> None:
        super().reset()
        cls.bypass_calls = 0
        cls.events = []

    def google_get(self, *_args: object, **kwargs: Any) -> None:
        bypass = bool(kwargs.get("bypass_cloudflare"))
        type(self).events.append("nav:bypass" if bypass else "nav:google_get")
        self._navigate()
        if bypass:
            type(self).bypass_calls += 1
            self.page_html = "<html><body>ok</body></html>"
        else:
            self.page_html = type(self).challenge_html
            self.on_challenge()

    def detect_and_bypass_cloudflare(self) -> None:
        type(self).events.append("inpage_bypass")

    def on_challenge(self) -> None:
        """Hook for the first (non-bypass) navigation's challenge surface."""


class _DriverSignalDriver(_EscalatingDriver):
    """Clean-looking HTML, but the driver flags the page as bot-detected."""

    navigate_calls: ClassVar[int] = 0
    bypass_calls: ClassVar[int] = 0
    events: ClassVar[list[object]] = []
    challenge_html = "<html><body>Verify you are human</body></html>"

    def is_bot_detected(self) -> bool:
        return not type(self).bypass_calls


class _HeaderChallengeDriver(_EscalatingDriver):
    """Clean HTML; only the main-frame response headers carry the challenge."""

    navigate_calls: ClassVar[int] = 0
    bypass_calls: ClassVar[int] = 0
    events: ClassVar[list[object]] = []
    challenge_html = "<html><body>ok</body></html>"
    status: ClassVar[int] = 200
    headers: ClassVar[dict[str, str]] = {"cf-mitigated": "challenge"}

    def on_challenge(self) -> None:
        self.document_tab.respond(type(self).status, type(self).headers)


class _DataDomeHeaderDriver(_HeaderChallengeDriver):
    navigate_calls: ClassVar[int] = 0
    bypass_calls: ClassVar[int] = 0
    events: ClassVar[list[object]] = []
    status = 403
    headers: ClassVar[dict[str, str]] = {"x-datadome": "protected"}


class _RaisingEscalatingDriver(_EscalatingDriver):
    """The first navigation times out while a Cloudflare challenge is showing."""

    navigate_calls: ClassVar[int] = 0
    bypass_calls: ClassVar[int] = 0
    events: ClassVar[list[object]] = []

    def on_challenge(self) -> None:
        raise TimeoutError("Navigation timeout after 15s")


class _DataDomeEscalatingDriver(_EscalatingDriver):
    navigate_calls: ClassVar[int] = 0
    bypass_calls: ClassVar[int] = 0
    challenge_html = (
        '<html><script src="https://geo.captcha-delivery.com/x.js"></script>'
        "DataDome interstitial</html>"
    )


class BrowserTierBypassTests(unittest.TestCase):
    def test_settle_invokes_cloudflare_bypass_on_challenge(self) -> None:
        from unittest.mock import MagicMock

        from app.engine.executor import BotasaurusAttemptExecutor
        from app.engine.work_lease import WorkLease
        from app.infra.xhr_collector import XhrCollector

        driver = MagicMock()
        driver.page_html = "<title>Just a moment...</title>cf-challenge"
        executor = BotasaurusAttemptExecutor(
            driver,
            XhrCollector("https://example.com"),
            WorkLease.tracking_only(),
            scrape_request(url="https://example.com"),
        )
        with patch("app.engine.executor.wait_for_readiness", return_value=None):
            executor.run(
                NavigationMode.GET,
                5,
                defers_bypass=lambda _: False,
                egress_check=lambda: None,
            )
        driver.detect_and_bypass_cloudflare.assert_called_once_with()


class BrowserTierChallengeTests(unittest.TestCase):
    def _execute(
        self,
        driver_cls: type[_ScenarioDriver],
        *,
        navigation_mode: NavigationMode,
        max_retries: int,
        request_id: str,
    ) -> ScrapeError:
        driver_cls.reset()
        payload = scrape_request(
            execution_mode=ExecutionMode.BROWSER,
            navigation_mode=navigation_mode,
            max_retries=max_retries,
        )
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            with patch("botasaurus.browser.Driver", driver_cls):
                result = engine.execute(payload, request_id=request_id)
        self.assertIsInstance(result, ScrapeError)
        assert isinstance(result, ScrapeError)
        return result

    def test_timeout_with_challenge_html_returns_challenge_block(self) -> None:
        result = self._execute(
            _ChallengeHtmlDriver,
            navigation_mode=NavigationMode.GET,
            max_retries=0,
            request_id="req-timeout-challenge",
        )
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertIsNone(result.diagnostics.timeout_phase)
        assert result.diagnostics.challenge is not None
        self.assertTrue(result.diagnostics.challenge.detected)
        self.assertEqual(_ChallengeHtmlDriver.navigate_calls, 1)

    def test_timeout_with_clean_page_returns_timeout_work(self) -> None:
        result = self._execute(
            _CleanTimeoutDriver,
            navigation_mode=NavigationMode.GET,
            max_retries=0,
            request_id="req-timeout-clean",
        )
        self.assertEqual(result.error_category, ErrorCategory.TIMEOUT)
        self.assertEqual(result.diagnostics.timeout_phase, TimeoutPhase.WORK)

    def test_hard_block_aborts_remaining_strategies(self) -> None:
        result = self._execute(
            _HardBlockDriver,
            navigation_mode=NavigationMode.AUTO,
            max_retries=2,
            request_id="req-hard-block",
        )
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertIsNone(result.diagnostics.timeout_phase)
        self.assertEqual(result.diagnostics.attempts, 1)
        self.assertEqual(_HardBlockDriver.navigate_calls, 1)
        assert result.diagnostics.challenge is not None
        self.assertTrue(result.diagnostics.challenge.blocked)
        self.assertFalse(result.diagnostics.challenge.detected)

    def test_persistent_challenge_escalates_once_then_fails_closed(self) -> None:
        result = self._execute(
            _SoftChallengeDriver,
            navigation_mode=NavigationMode.AUTO,
            max_retries=2,
            request_id="req-challenge-persistent",
        )
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertEqual(result.diagnostics.attempts, 2)
        self.assertEqual(_SoftChallengeDriver.navigate_calls, 2)
        assert result.diagnostics.challenge is not None
        self.assertTrue(result.diagnostics.challenge.detected)

    def _run_success(
        self, driver_cls: type[_EscalatingDriver], request_id: str, **patches: Any
    ) -> Any:
        driver_cls.reset()
        payload = scrape_request(
            execution_mode=ExecutionMode.BROWSER,
            navigation_mode=NavigationMode.AUTO,
            max_retries=2,
        )
        real_timed = WorkLease.timed

        def spy(lease: WorkLease, phase: WallPhase) -> Any:
            driver_cls.events.append(phase)
            return real_timed(lease, phase)

        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            with (
                patch("botasaurus.browser.Driver", driver_cls),
                patch.object(WorkLease, "timed", spy),
            ):
                return engine.execute(payload, request_id=request_id)

    def _assert_escalated(
        self, driver_cls: type[_EscalatingDriver], result: Any
    ) -> None:
        self.assertNotIsInstance(result, ScrapeError)
        self.assertEqual(result.diagnostics.attempts, 2)
        self.assertEqual(
            result.diagnostics.strategy_used, NavigationMode.GOOGLE_GET_BYPASS
        )
        self.assertEqual(driver_cls.bypass_calls, 1)

    def test_cloudflare_challenge_escalates_to_bypass_strategy(self) -> None:
        result = self._run_success(_EscalatingDriver, "req-escalate")
        self._assert_escalated(_EscalatingDriver, result)
        events = _EscalatingDriver.events
        # the executor's settle also times BYPASS, so pin the phase of each navigate.
        self.assertEqual(events[events.index("nav:google_get") - 1], WallPhase.NAVIGATE)
        self.assertEqual(events[events.index("nav:bypass") - 1], WallPhase.BYPASS)

    def test_escalation_is_logged_with_attribution(self) -> None:
        with self.assertLogs(level="INFO") as logs:
            self._run_success(_EscalatingDriver, "req-escalate-log")
        line = next(m for m in logs.output if "scrape_challenge_escalated" in m)
        for fragment in (
            "attempt=1",
            "vendor=cloudflare",
            "signal=html",
            "step_budget_left_s=",
        ):
            self.assertIn(fragment, line)

    def test_header_only_cloudflare_marker_escalates_post_settle(self) -> None:
        result = self._run_success(_HeaderChallengeDriver, "req-header-cf")
        self._assert_escalated(_HeaderChallengeDriver, result)
        # The escalating attempt skips the in-page bypass: one bypass, not two.
        self.assertNotIn("inpage_bypass", _HeaderChallengeDriver.events)

    def test_navigation_timeout_on_cloudflare_challenge_escalates(self) -> None:
        result = self._run_success(_RaisingEscalatingDriver, "req-exc-escalate")
        self._assert_escalated(_RaisingEscalatingDriver, result)

    def test_egress_block_at_escalation_is_returned_not_retried(self) -> None:
        blocked = validation_error("https://example.com/", "blocked hop")
        with patch(
            "app.engine.browser_tier._egress_block", side_effect=[None, blocked]
        ):
            result = self._run_success(_EscalatingDriver, "req-egress")
        self.assertIs(result, blocked)
        self.assertEqual(_EscalatingDriver.bypass_calls, 0)

    def test_datadome_header_block_post_settle_fails_closed(self) -> None:
        result = self._execute(
            _DataDomeHeaderDriver,
            navigation_mode=NavigationMode.AUTO,
            max_retries=2,
            request_id="req-datadome-header",
        )
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertEqual(result.diagnostics.attempts, 1)
        self.assertEqual(_DataDomeHeaderDriver.bypass_calls, 0)

    def test_driver_signal_escalates_to_bypass_strategy(self) -> None:
        result = self._run_success(_DriverSignalDriver, "req-driver-signal")
        self._assert_escalated(_DriverSignalDriver, result)

    def test_datadome_challenge_does_not_escalate(self) -> None:
        result = self._execute(
            _DataDomeEscalatingDriver,
            navigation_mode=NavigationMode.AUTO,
            max_retries=2,
            request_id="req-datadome",
        )
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertEqual(result.diagnostics.attempts, 1)
        self.assertEqual(_DataDomeEscalatingDriver.bypass_calls, 0)

    def test_exhausted_budget_does_not_escalate(self) -> None:
        with patch(
            "app.engine.browser_tier.browser_step_budget_seconds",
            side_effect=[30, 0],
        ):
            result = self._execute(
                _EscalatingDriver,
                navigation_mode=NavigationMode.AUTO,
                max_retries=2,
                request_id="req-no-budget",
            )
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertEqual(result.diagnostics.attempts, 1)
        self.assertEqual(_EscalatingDriver.bypass_calls, 0)

    def test_unreadable_hung_surface_returns_challenge_block(self) -> None:
        _CleanTimeoutDriver.reset()
        payload = scrape_request(
            execution_mode=ExecutionMode.BROWSER,
            navigation_mode=NavigationMode.GET,
            max_retries=0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            with (
                patch("botasaurus.browser.Driver", _CleanTimeoutDriver),
                patch(
                    "app.engine.executor.BotasaurusAttemptExecutor.inspect_failure",
                    return_value=None,
                ),
            ):
                result = engine.execute(payload, request_id="req-unreadable")
        self.assertIsInstance(result, ScrapeError)
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertIsNone(result.diagnostics.timeout_phase)
        assert result.diagnostics.challenge is not None
        self.assertEqual(result.diagnostics.challenge.marker, "unreadable_surface")
        self.assertEqual(_CleanTimeoutDriver.navigate_calls, 1)

    def test_mid_wait_challenge_returns_challenge_block(self) -> None:
        class _MidWaitChallengeDriver(_ScenarioDriver):
            navigate_calls: ClassVar[int] = 0
            page_body = "<html><title>Just a moment...</title>cf-challenge</html>"
            wait_calls: ClassVar[int] = 0

            def wait_for_element(self, *_args: object, **_kwargs: Any) -> None:
                type(self).wait_calls += 1
                raise TimeoutError("element not found")

        _MidWaitChallengeDriver.reset()
        _MidWaitChallengeDriver.wait_calls = 0
        payload = scrape_request(
            execution_mode=ExecutionMode.BROWSER,
            navigation_mode=NavigationMode.GET,
            max_retries=0,
            wait_for_selector="#content",
            wait_timeout_seconds=4,
        )
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            with patch("botasaurus.browser.Driver", _MidWaitChallengeDriver):
                result = engine.execute(payload, request_id="req-mid-wait")
        self.assertIsInstance(result, ScrapeError)
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertIsNone(result.diagnostics.timeout_phase)
        # First chunk probes challenge and fails closed — no full 4s burn.
        self.assertEqual(_MidWaitChallengeDriver.wait_calls, 1)
        self.assertEqual(_MidWaitChallengeDriver.navigate_calls, 1)
