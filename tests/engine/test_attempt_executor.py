"""The attempt loop runs on the ``AttemptExecutor`` port alone."""

import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import patch

from app.config import get_settings
from app.engine import ScraperEngine
from app.engine.driver_protocol import DriverProtocol
from app.engine.engines import BotasaurusEngine
from app.engine.executor import AttemptResult, BotasaurusAttemptExecutor
from app.engine.work_lease import WorkLease
from app.infra.detector import ChallengeAssessment
from app.infra.metadata import MetadataResult
from app.infra.xhr_collector import XhrCollector
from app.schemas.enums import ErrorCategory, NavigationMode
from app.schemas.response import ScrapeError, ScrapeSuccess, validation_error
from tests.support.factories import scrape_request
from tests.support.fakes import FakeDriver

CLOUDFLARE = ChallengeAssessment(
    blocked_detected=False,
    challenge_detected=True,
    detected_marker="Just a moment...",
)
CLEAN = ChallengeAssessment(blocked_detected=False, challenge_detected=False)
META = MetadataResult(200, None, "https://example.com/")


class _FakeExecutor:
    """Scripted attempts; never touches a driver."""

    def __init__(self, script: list[AttemptResult]) -> None:
        self.script = script
        self.strategies: list[NavigationMode] = []
        self.inspected = 0
        self.defers: list[bool] = []

    def run(
        self,
        strategy: NavigationMode,
        budget_seconds: int,
        *,
        defers_bypass: Callable[[ChallengeAssessment], bool],
        egress_check: Callable[[], ScrapeError | None],
    ) -> AttemptResult:
        self.strategies.append(strategy)
        self.defers.append(defers_bypass(CLOUDFLARE))
        return self.script.pop(0)

    def begin_attempt(self) -> None:
        return None

    def egress_block_reason(self) -> str | None:
        return None

    def close(self) -> None:
        return None

    def inspect_failure(self) -> ChallengeAssessment | None:
        self.inspected += 1
        return CLOUDFLARE


class AttemptLoopTests(unittest.TestCase):
    def _execute(
        self, executor: _FakeExecutor, request_id: str
    ) -> ScrapeSuccess | ScrapeError:
        payload = scrape_request(
            execution_mode="browser", navigation_mode="auto", max_retries=2
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("botasaurus.browser.Driver", FakeDriver),
            patch.object(BotasaurusEngine, "new_executor", return_value=executor),
        ):
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            return engine.execute(payload, request_id=request_id)

    def test_loop_escalates_to_bypass_through_the_port(self) -> None:
        executor = _FakeExecutor(
            [
                AttemptResult(
                    html="x", meta=META, assessment=CLOUDFLARE, xhr=[], cookies={}
                ),
                AttemptResult(
                    html="<p>ok</p>", meta=META, assessment=CLEAN, xhr=[], cookies={}
                ),
            ]
        )
        result = self._execute(executor, "req-fake-escalate")
        self.assertIsInstance(result, ScrapeSuccess)
        self.assertEqual(
            executor.strategies,
            [NavigationMode.GOOGLE_GET, NavigationMode.GOOGLE_GET_BYPASS],
        )
        # The loop's predicate: escalate on attempt 1, never on the bypass attempt.
        self.assertEqual(executor.defers, [True, False])

    def test_exception_path_checks_egress_before_inspecting(self) -> None:
        blocked = validation_error("https://example.com/", "blocked hop")
        executor = _FakeExecutor([AttemptResult(exc=TimeoutError("nav"))])
        with patch("app.engine.browser_tier._egress_block", return_value=blocked):
            result = self._execute(executor, "req-egress-first")
        self.assertIs(result, blocked)
        self.assertEqual(executor.inspected, 0)

    def test_exception_path_inspects_then_escalates(self) -> None:
        executor = _FakeExecutor(
            [
                AttemptResult(exc=TimeoutError("nav")),
                AttemptResult(
                    html="ok", meta=META, assessment=CLEAN, xhr=[], cookies={}
                ),
            ]
        )
        result = self._execute(executor, "req-inspect-escalate")
        self.assertIsInstance(result, ScrapeSuccess)
        self.assertEqual(executor.inspected, 1)
        self.assertEqual(executor.strategies[-1], NavigationMode.GOOGLE_GET_BYPASS)

    def test_unclean_surface_after_bypass_fails_closed(self) -> None:
        executor = _FakeExecutor(
            [AttemptResult(mid_wait=CLOUDFLARE), AttemptResult(mid_wait=CLOUDFLARE)]
        )
        result = self._execute(executor, "req-fail-closed")
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertEqual(result.diagnostics.attempts, 2)


CHALLENGE_HTML = "<title>Just a moment...</title>cf-challenge"


class _BypassDriver(FakeDriver):
    """Shows a challenge until the in-page bypass runs, then a clean page."""

    def __init__(self) -> None:
        super().__init__()
        self.page_html = CHALLENGE_HTML
        self.bypass_calls = 0

    def detect_and_bypass_cloudflare(self) -> None:
        self.bypass_calls += 1
        self.page_html = "<html><body>after bypass</body></html>"

    def get_cookies(self) -> list[dict[str, str]]:
        return [{"name": "sid", "value": "1", "domain": "example.com"}]


class BotasaurusExecutorTests(unittest.TestCase):
    def _executor(self, driver: FakeDriver) -> BotasaurusAttemptExecutor:
        return BotasaurusAttemptExecutor(
            cast(DriverProtocol, driver),
            XhrCollector("https://example.com/"),
            WorkLease.tracking_only(),
            scrape_request(url="https://example.com/"),
        )

    def _run(
        self,
        driver: FakeDriver,
        *,
        defers: bool = False,
        egress: ScrapeError | None = None,
    ) -> AttemptResult:
        return self._executor(driver).run(
            NavigationMode.GET,
            5,
            defers_bypass=lambda _found: defers,
            egress_check=lambda: egress,
        )

    def test_deferred_bypass_skips_inpage_bypass_and_harvests_once(self) -> None:
        driver = _BypassDriver()
        with (
            patch("app.engine.executor.wait_for_readiness", return_value=None),
            patch("app.engine.executor.harvest_xhr", return_value=[]) as harvest,
        ):
            result = self._run(driver, defers=True)
        self.assertEqual(driver.bypass_calls, 0)
        harvest.assert_called_once()
        assert result.assessment is not None
        self.assertFalse(result.assessment.is_clean)
        self.assertEqual(result.html, CHALLENGE_HTML)

    def test_inpage_bypass_rereads_page_state(self) -> None:
        driver = _BypassDriver()
        with (
            patch("app.engine.executor.wait_for_readiness", return_value=None),
            patch("app.engine.executor.harvest_xhr", return_value=[]) as harvest,
        ):
            result = self._run(driver)
        self.assertEqual(driver.bypass_calls, 1)
        harvest.assert_called_once()
        assert result.assessment is not None
        self.assertTrue(result.assessment.is_clean)
        self.assertIn("after bypass", result.html)

    def test_egress_block_short_circuits_before_wait(self) -> None:
        blocked = validation_error("https://example.com/", "blocked hop")
        with patch("app.engine.executor.wait_for_readiness") as wait:
            result = self._run(FakeDriver(), egress=blocked)
        self.assertIs(result.blocked, blocked)
        wait.assert_not_called()

    def test_mid_wait_challenge_skips_settle(self) -> None:
        driver = _BypassDriver()
        with patch("app.engine.executor.harvest_xhr") as harvest:
            result = self._run(driver)
        assert result.mid_wait is not None
        self.assertIsNone(result.meta)
        harvest.assert_not_called()
        self.assertEqual(driver.bypass_calls, 0)

    def test_success_populates_cookies(self) -> None:
        driver = _BypassDriver()
        driver.page_html = "<html><body>ok</body></html>"
        result = self._run(driver)
        self.assertEqual(result.cookies, {"sid": "1"})
        assert result.meta is not None
        self.assertEqual(result.meta.final_url, "https://example.com/")


class AttemptResultTests(unittest.TestCase):
    def test_exactly_one_outcome(self) -> None:
        with self.assertRaises(ValueError):
            AttemptResult()
        with self.assertRaises(ValueError):
            AttemptResult(exc=TimeoutError(), mid_wait=CLOUDFLARE)

    def test_settled_needs_meta_and_assessment(self) -> None:
        with self.assertRaises(ValueError):
            AttemptResult(assessment=CLEAN)
        with self.assertRaises(ValueError):
            AttemptResult(meta=META)


if __name__ == "__main__":
    unittest.main()
