"""Browser-tier engine fallback: first arm logged per engine, Botasaurus behind Camoucat."""

import time
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from app.config import Settings
from app.engine.browser_tier import run_browser_tier
from app.engine.budget import MIN_ESCALATE_REMAINING_SECONDS
from app.engine.engines import RemoteEngine
from app.engine.envelope import build_error
from app.engine.work_lease import WorkLease
from app.logging_config import get_logger
from app.schemas.enums import EngineName, ErrorCategory
from app.schemas.response import ScrapeError, ScrapeSuccess
from tests.support.factories import scrape_request

BOTH = [EngineName.CAMOUCAT, EngineName.BOTASAURUS]


def _error(category: ErrorCategory) -> ScrapeError:
    return build_error(
        "https://example.com/", "boom", request_id="r1", error_category=category
    )


class _Pool:
    def __init__(self, ready: bool) -> None:
        self.ready = ready

    def has_ready_spare(self) -> bool:
        return self.ready


class _Session:
    request_id = "r1"

    def __init__(self, *, warm_spare: bool = False) -> None:
        self.engine = SimpleNamespace(warm_pool=_Pool(warm_spare))


class EngineFallbackTests(unittest.TestCase):
    def _run(
        self,
        results: list[Any],
        *,
        started_ago: float = 0.0,
        warm_spare: bool = False,
    ) -> tuple[Any, WorkLease, list[EngineName]]:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        lease = WorkLease.tracking_only(settings=settings)
        ran: list[EngineName] = []
        queue = iter(results)

        def arm(engine: Any, *_: Any, **__: Any) -> Any:
            ran.append(engine.name)
            item = next(queue)
            if isinstance(item, Exception):
                raise item
            return item

        with (
            patch("app.engine.browser_tier.resolve_engines", return_value=BOTH),
            patch("app.engine.browser_tier._run_arm", arm),
        ):
            result = run_browser_tier(
                scrape_request(execution_mode="browser"),
                _Session(warm_spare=warm_spare),  # pyright: ignore[reportArgumentType]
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
                self.assertEqual(snap.engine, EngineName.CAMOUCAT)
                self.assertEqual(
                    [(a.engine, a.outcome) for a in snap.arms],
                    [
                        (EngineName.CAMOUCAT, category.value),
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
                self.assertEqual(ran, [EngineName.CAMOUCAT])
                self.assertEqual(len(lease.snapshot().arms), 1)

    def test_no_fallback_when_less_than_escalation_budget_remains(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        first = _error(ErrorCategory.NAVIGATION_ERROR)
        result, _, ran = self._run(
            [first], started_ago=settings.scrape_timeout_seconds - 3
        )
        self.assertIs(result, first)
        self.assertEqual(ran, [EngineName.CAMOUCAT])

    def test_cold_boot_allowance_applies_unless_a_spare_is_ready(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        ago = settings.scrape_timeout_seconds - MIN_ESCALATE_REMAINING_SECONDS - 1
        # ~9 s left: above the escalation floor, below floor + cold boot.
        _, _, cold = self._run(
            [_error(ErrorCategory.NAVIGATION_ERROR)], started_ago=ago
        )
        self.assertEqual(cold, [EngineName.CAMOUCAT])
        ok = ScrapeSuccess.model_construct()
        result, _, warm = self._run(
            [_error(ErrorCategory.NAVIGATION_ERROR), ok],
            started_ago=ago,
            warm_spare=True,
        )
        self.assertIs(result, ok)
        self.assertEqual(warm, BOTH)

    def test_first_arm_crash_is_recorded_and_falls_back(self) -> None:
        ok = ScrapeSuccess.model_construct()
        result, lease, ran = self._run([RuntimeError("camoucat crashed"), ok])
        self.assertIs(result, ok)
        self.assertEqual(ran, BOTH)
        self.assertEqual(
            [(a.engine, a.outcome) for a in lease.snapshot().arms],
            [(EngineName.CAMOUCAT, "exception"), (EngineName.BOTASAURUS, "ok")],
        )

    def test_crash_on_the_last_arm_reraises_and_is_recorded(self) -> None:
        crash = RuntimeError("botasaurus crashed")
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        lease = WorkLease.tracking_only(settings=settings)
        queue = iter([_error(ErrorCategory.NAVIGATION_ERROR), crash])

        def arm(*_: Any, **__: Any) -> Any:
            item = next(queue)
            if isinstance(item, Exception):
                raise item
            return item

        with (
            patch("app.engine.browser_tier.resolve_engines", return_value=BOTH),
            patch("app.engine.browser_tier._run_arm", arm),
            self.assertRaises(RuntimeError),
        ):
            run_browser_tier(
                scrape_request(execution_mode="browser"),
                _Session(),  # pyright: ignore[reportArgumentType]
                time.monotonic(),
                lease,
                settings=settings,
            )
        self.assertEqual(
            [a.outcome for a in lease.snapshot().arms],
            ["navigation_error", "exception"],
        )

    def test_crash_without_budget_for_a_fallback_reraises(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        with self.assertRaises(RuntimeError):
            self._run(
                [RuntimeError("boom")],
                started_ago=settings.scrape_timeout_seconds - 3,
            )


class _FakeExecutor:
    def __init__(
        self, events: list[str], label: str, result: Any, lease: WorkLease
    ) -> None:
        self.events, self.label, self.result, self.lease = events, label, result, lease

    def begin_attempt(self) -> None:
        pass

    def run(self, *_: Any, **__: Any) -> Any:
        self.events.append(f"run:{self.label}")
        self.lease.set_warm_hit(True)
        return SimpleNamespace(blocked=self.result)

    def close(self) -> None:
        self.events.append(f"close:{self.label}")


class _FakeRemote(RemoteEngine):
    """A RemoteEngine whose executor is scripted; ``name`` picks the arm slot."""

    def __init__(
        self,
        name: EngineName,
        events: list[str],
        result: Any,
        lease: WorkLease,
        boot_error: Exception | None = None,
    ) -> None:
        super().__init__()
        self.name = name
        self.events, self.result, self.lease = events, result, lease
        self.boot_error = boot_error
        self.seen: list[Any] = []

    def new_executor(self, payload: Any, lease: WorkLease, settings: Any) -> Any:
        self.events.append(f"boot:{self.name.value}")
        if self.boot_error is not None:
            # state the previous arm left behind must already be reset
            self.seen.append(lease.snapshot())
            raise self.boot_error
        return _FakeExecutor(self.events, self.name.value, self.result, lease)


class EngineArmLifecycleTests(unittest.TestCase):
    def _run(self, first: _FakeRemote, second: _FakeRemote, lease: WorkLease) -> Any:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        engines = {EngineName.CAMOUCAT: first, EngineName.BOTASAURUS: second}
        with (
            patch("app.engine.browser_tier.get_engine", engines.__getitem__),
            patch("app.engine.browser_tier.resolve_engines", return_value=BOTH),
        ):
            return run_browser_tier(
                scrape_request(execution_mode="browser"),
                _Session(warm_spare=True),  # pyright: ignore[reportArgumentType]
                time.monotonic(),
                lease,
                settings=settings,
            )

    def test_first_executor_closes_before_the_second_arm_boots(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        lease = WorkLease.tracking_only(settings=settings)
        events: list[str] = []
        ok = ScrapeSuccess.model_construct()
        first = _FakeRemote(
            EngineName.CAMOUCAT, events, _error(ErrorCategory.NAVIGATION_ERROR), lease
        )
        second = _FakeRemote(EngineName.BOTASAURUS, events, ok, lease)
        self.assertIs(self._run(first, second, lease), ok)
        self.assertEqual(
            events,
            [
                "boot:camoucat",
                "run:camoucat",
                "close:camoucat",
                "boot:botasaurus",
                "run:botasaurus",
                "close:botasaurus",
            ],
        )

    def test_second_arm_boot_failure_reports_the_second_arms_state(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        lease = WorkLease.tracking_only(settings=settings)
        events: list[str] = []
        first = _FakeRemote(
            EngineName.CAMOUCAT, events, _error(ErrorCategory.NAVIGATION_ERROR), lease
        )
        second = _FakeRemote(
            EngineName.BOTASAURUS, events, None, lease, boot_error=ValueError("no boot")
        )
        result = self._run(first, second, lease)
        assert isinstance(result, ScrapeError)
        snap = lease.snapshot()
        self.assertEqual(snap.engine, EngineName.CAMOUCAT)
        self.assertEqual(snap.attempts, 0)
        self.assertIsNone(snap.strategy_used)
        self.assertIsNone(snap.warm_hit)
        self.assertEqual(second.seen[0].attempts, 0)
        self.assertEqual(
            [(a.engine, a.outcome) for a in snap.arms],
            [
                (EngineName.CAMOUCAT, "navigation_error"),
                (EngineName.BOTASAURUS, "navigation_error"),
            ],
        )
