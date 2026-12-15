"""The attempt loop runs on the ``AttemptExecutor`` port alone."""

import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from app.config import get_settings
from app.engine import ScraperEngine
from app.engine.engines import BotasaurusEngine
from app.engine.executor import AttemptResult
from app.infra.detector import ChallengeAssessment
from app.infra.metadata import MetadataResult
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


if __name__ == "__main__":
    unittest.main()
