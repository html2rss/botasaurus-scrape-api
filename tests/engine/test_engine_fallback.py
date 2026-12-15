"""Browser-tier engine fallback: first arm logged per engine, Botasaurus behind Camoufox."""

import time
import unittest
from typing import Any
from unittest.mock import patch

from app.config import Settings
from app.engine.browser_tier import run_browser_tier
from app.engine.envelope import build_error
from app.engine.work_lease import WorkLease
from app.logging_config import get_logger
from app.schemas.enums import EngineName, ErrorCategory
from app.schemas.response import ScrapeError, ScrapeSuccess
from tests.support.factories import scrape_request

BOTH = [EngineName.CAMOUFOX, EngineName.BOTASAURUS]


def _error(category: ErrorCategory) -> ScrapeError:
    return build_error(
        "https://example.com/", "boom", request_id="r1", error_category=category
    )


class _Session:
    request_id = "r1"


class EngineFallbackTests(unittest.TestCase):
    def _run(
        self, results: list[Any], *, started_ago: float = 0.0
    ) -> tuple[Any, WorkLease, list[EngineName]]:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        lease = WorkLease.tracking_only(settings=settings)
        ran: list[EngineName] = []
        queue = iter(results)

        def arm(engine: Any, *_: Any, **__: Any) -> Any:
            ran.append(engine.name)
            return next(queue)

        with (
            patch("app.engine.browser_tier.resolve_engines", return_value=BOTH),
            patch("app.engine.browser_tier._run_arm", arm),
        ):
            result = run_browser_tier(
                scrape_request(execution_mode="browser"),
                _Session(),  # pyright: ignore[reportArgumentType]
                time.monotonic() - started_ago,
                lease,
                settings=settings,
            )
        return result, lease, ran

    def test_failed_first_arm_falls_back_and_both_arms_are_recorded(self) -> None:
        for category in (ErrorCategory.CHALLENGE_BLOCK, ErrorCategory.NAVIGATION_ERROR):
            with self.subTest(category=category):
                ok = ScrapeSuccess.model_construct()
                with self.assertLogs(get_logger(), level="INFO") as logs:
                    result, lease, ran = self._run([_error(category), ok])
                self.assertIs(result, ok)
                self.assertEqual(ran, BOTH)
                self.assertIn("scrape_engine_fallback", "\n".join(logs.output))
                snap = lease.snapshot()
                self.assertEqual(snap.engine, EngineName.CAMOUFOX)
                self.assertEqual(
                    [(a.engine, a.outcome) for a in snap.arms],
                    [
                        (EngineName.CAMOUFOX, category.value),
                        (EngineName.BOTASAURUS, "ok"),
                    ],
                )

    def test_timeout_validation_and_success_do_not_fall_back(self) -> None:
        for first in (
            _error(ErrorCategory.TIMEOUT),
            _error(ErrorCategory.VALIDATION),
            ScrapeSuccess.model_construct(),
        ):
            with self.subTest(first=type(first).__name__):
                result, lease, ran = self._run([first])
                self.assertIs(result, first)
                self.assertEqual(ran, [EngineName.CAMOUFOX])
                self.assertEqual(len(lease.snapshot().arms), 1)

    def test_no_fallback_when_less_than_escalation_budget_remains(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        first = _error(ErrorCategory.NAVIGATION_ERROR)
        result, _, ran = self._run(
            [first], started_ago=settings.scrape_timeout_seconds - 3
        )
        self.assertIs(result, first)
        self.assertEqual(ran, [EngineName.CAMOUFOX])
