"""scrape_finished attributes wall time to phases; strategy and caller are logged."""

import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pydantic import ValidationError

from app.config import get_settings
from app.domain.scrape_service import ScrapeService
from app.engine import ScraperEngine
from tests.domain.test_scrape_finished_event import (
    _capture_logger,  # pyright: ignore[reportPrivateUsage]
)
from tests.engine.test_browser_tier_challenge import (
    _HardBlockDriver,  # pyright: ignore[reportPrivateUsage]
    _ScenarioDriver,  # pyright: ignore[reportPrivateUsage]
)
from tests.support.factories import scrape_request


class _SlowDriver(_ScenarioDriver):
    def _navigate(self) -> None:
        time.sleep(0.02)
        super()._navigate()


def _slow_escalation(*_args: object, **_kwargs: Any) -> None:
    time.sleep(0.02)


class PhaseTimingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        settings = get_settings()
        self.service = ScrapeService(
            settings=settings,
            engine=ScraperEngine(settings=settings, runtime_root=Path(self.tmp.name)),
            executor=ThreadPoolExecutor(max_workers=1),
        )

    async def asyncTearDown(self) -> None:
        self.service.executor.shutdown(wait=False, cancel_futures=True)
        self.tmp.cleanup()

    async def _finished(
        self, driver_cls: type[_ScenarioDriver], **kwargs: Any
    ) -> dict[str, Any]:
        driver_cls.reset()
        logger, stream, handler = _capture_logger("json")
        try:
            with (
                patch("botasaurus.browser.Driver", driver_cls),
                patch(
                    "app.engine.orchestrator.run_request_tier",
                    side_effect=_slow_escalation,
                ),
            ):
                await self.service.process(scrape_request(**kwargs))
        finally:
            logger.removeHandler(handler)
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        (finished,) = [e for e in events if e.get("event_name") == "scrape_finished"]
        return finished

    async def test_auto_escalation_attributes_http_boot_and_navigate(self) -> None:
        event = await self._finished(
            _SlowDriver, execution_mode="auto", caller="web.create"
        )
        phases = ("queue_ms", "http_tier_ms", "boot_ms", "navigate_ms")
        for key in phases:
            self.assertIn(key, event)
        self.assertGreaterEqual(event["http_tier_ms"], 20)
        self.assertGreaterEqual(event["navigate_ms"], 20)
        self.assertLessEqual(
            sum(event[k] for k in phases), event["duration_ms"] + len(phases)
        )
        self.assertNotIn("bypass_ms", event)
        self.assertEqual(event["strategy_used"], "google_get")
        self.assertEqual(event["caller"], "web.create")

    async def test_challenge_block_logs_bypass_ms(self) -> None:
        event = await self._finished(
            _HardBlockDriver, execution_mode="browser", max_retries=1
        )
        self.assertEqual(event["outcome"], "challenge_block")
        self.assertIn("bypass_ms", event)
        self.assertNotIn("http_tier_ms", event)
        self.assertIsNotNone(event["strategy_used"])

    async def test_caller_omitted_when_unset(self) -> None:
        event = await self._finished(_ScenarioDriver, execution_mode="browser")
        self.assertNotIn("caller", event)


class CallerValidationTests(unittest.TestCase):
    def test_caller_round_trips(self) -> None:
        self.assertEqual(
            scrape_request(caller="web.refresh:cron").caller, "web.refresh:cron"
        )

    def test_invalid_caller_rejected(self) -> None:
        for bad in ("Web", "-x", "has space", "a" * 65, ""):
            with self.assertRaises(ValidationError):
                scrape_request(caller=bad)


if __name__ == "__main__":
    unittest.main()
