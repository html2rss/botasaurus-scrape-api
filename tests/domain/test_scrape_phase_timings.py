"""scrape_finished attributes wall time to phases; strategy and caller are logged."""

import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

from app.config import get_settings
from app.domain.scrape_service import ScrapeService, _caller_label  # pyright: ignore[reportPrivateUsage]
from app.engine import ScraperEngine
from app.engine.work_lease import WorkLease
from app.schemas.enums import WallPhase
from tests.domain.test_scrape_finished_event import (
    _capture_logger,  # pyright: ignore[reportPrivateUsage]
)
from tests.engine.test_browser_tier_challenge import (
    _HardBlockDriver,  # pyright: ignore[reportPrivateUsage]
    _ScenarioDriver,  # pyright: ignore[reportPrivateUsage]
)
from tests.support.factories import scrape_request


class _HangingNavDriver(_ScenarioDriver):
    def _navigate(self) -> None:
        time.sleep(2.5)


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


class CallerLabelTests(unittest.TestCase):
    def test_caller_accepts_any_string_and_is_sanitized_at_log_time(self) -> None:
        self.assertEqual(scrape_request(caller="Web Refresh!").caller, "Web Refresh!")
        self.assertEqual(_caller_label("Web Refresh!"), "webrefresh")
        self.assertEqual(_caller_label("web.refresh:cron"), "web.refresh:cron")
        self.assertEqual(len(_caller_label("a" * 200) or ""), 64)
        self.assertIsNone(_caller_label("!!!"))
        self.assertIsNone(_caller_label(None))


class _Response:
    def __init__(self, text: str, status: int) -> None:
        self.text = text
        self.status_code = status
        self.headers: dict[str, str] = {}
        self.url = "https://example.com/"
        self.cookies: list[object] = []


class _SlowRequest:
    outcome: ClassVar[_Response | Exception]

    def get(self, *_args: object, **_kwargs: object) -> _Response:
        time.sleep(0.03)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def close(self) -> None:
        return None


class RequestTierDurationTests(unittest.TestCase):
    def _events(self, request_cls: type[_SlowRequest], mode: str) -> dict[str, Any]:
        logger, stream, handler = _capture_logger("json")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
                with (
                    patch("botasaurus.request.Request", request_cls),
                    patch("botasaurus.browser.Driver", _ScenarioDriver),
                ):
                    engine.execute(scrape_request(execution_mode=mode))
        finally:
            logger.removeHandler(handler)
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        return {e["event_name"]: e for e in lines if "event_name" in e}

    def test_escalating_reports_http_attempt_duration(self) -> None:
        _SlowRequest.outcome = _Response(
            "<html>Just a moment...cf-challenge</html>", 403
        )
        events = self._events(_SlowRequest, "auto")
        self.assertGreaterEqual(events["request_tier_escalating"]["duration_ms"], 30)

    def test_failed_reports_this_attempts_duration(self) -> None:
        _SlowRequest.outcome = RuntimeError("boom")
        events = self._events(_SlowRequest, "request")
        self.assertGreaterEqual(events["request_tier_failed"]["duration_ms"], 30)


class OpenPhaseTests(unittest.IsolatedAsyncioTestCase):
    def test_snapshot_counts_in_flight_phase(self) -> None:
        lease = WorkLease.tracking_only()
        with lease.timed(WallPhase.NAVIGATE):
            time.sleep(0.03)
            mid = lease.snapshot().phase_ms[WallPhase.NAVIGATE]
        self.assertGreaterEqual(mid, 30)
        self.assertGreaterEqual(lease.snapshot().phase_ms[WallPhase.NAVIGATE], mid)

    async def test_deadline_reclaim_logs_in_flight_navigate_ms(self) -> None:
        settings = get_settings().model_copy(update={"scrape_timeout_seconds": 2})
        with tempfile.TemporaryDirectory() as tmp:
            service = ScrapeService(
                settings=settings,
                engine=ScraperEngine(settings=settings, runtime_root=Path(tmp)),
                executor=ThreadPoolExecutor(max_workers=1),
            )
            logger, stream, handler = _capture_logger("json")
            try:
                with patch("botasaurus.browser.Driver", _HangingNavDriver):
                    outcome = await service.process(
                        scrape_request(execution_mode="browser")
                    )
            finally:
                logger.removeHandler(handler)
                service.executor.shutdown(wait=False, cancel_futures=True)
        self.assertEqual(outcome.status_code, 504)
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        (finished,) = [e for e in lines if e.get("event_name") == "scrape_finished"]
        self.assertEqual(finished["outcome"], "timeout")
        self.assertGreaterEqual(finished["navigate_ms"], 1000)


if __name__ == "__main__":
    unittest.main()
