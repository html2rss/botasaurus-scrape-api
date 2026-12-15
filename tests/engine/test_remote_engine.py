import json
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from app.config import Settings
from app.engine import ScraperEngine
from app.engine.browser_tier import run_browser_tier
from app.engine.engines import (
    _ENGINES,  # pyright: ignore[reportPrivateUsage]
    BotasaurusEngine,
    RemoteEngine,
    get_engine,
    get_local_engine,
    resolve_engines,
)
from app.engine.executor import AttemptResult
from app.engine.remote_executor import CamoufoxAttemptExecutor
from app.engine.session import ScrapeSession
from app.engine.work_lease import WorkLease
from app.logging_config import get_logger
from app.schemas.enums import (
    EngineName,
    ErrorCategory,
    NavigationMode,
    TimeoutPhase,
    WallPhase,
)
from app.schemas.response import ScrapeError, ScrapeSuccess
from app.security import egress_proxy
from render_contract.v1 import MAX_STEP_BUDGET_S
from tests.support.factories import scrape_request

SIDECAR = "http://camoufox:8080"
HTML = "<html><body><h1>Hello</h1><p>Plenty of readable text here.</p></body></html>"


def _settings(**env: str) -> Settings:
    values = {
        "SCRAPE_ENGINE": "camoufox",
        "CAMOUFOX_URL": SIDECAR,
        "EGRESS_BIND_HOST": "0.0.0.0",
        "EGRESS_ADVERTISE_HOST": "api",
        **env,
    }
    with patch.dict("os.environ", values, clear=True):
        return Settings(_env_file=None)  # pyright: ignore[reportCallIssue]


def _ok(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "html": HTML,
        "final_url": "https://example.com/final",
        "document": {"status": 200, "headers": {"content-type": "text/html"}},
        "xhr": [
            {
                "url": "https://example.com/api",
                "status": 200,
                "content_type": "application/json",
                "body": "{}",
            },
            {"url": "https://example.com/skipped", "status": 204},
        ],
        "cookies": [
            {"name": "a", "value": "1", "domain": ".example.com"},
            {"name": "b", "value": "2", "domain": "other.test"},
        ],
        "phase_ms": {"navigate": 120, "wait": 30, "bypass": 0, "harvest": 15},
    }
    return {**body, **overrides}


CHALLENGE_FIXTURES = Path(__file__).parents[1] / "fixtures" / "challenge"


class _Sidecar:
    def __init__(
        self,
        status: int = 200,
        body: dict[str, Any] | None = None,
        respond: Callable[[httpx.Request], httpx.Response] | None = None,
    ) -> None:
        self.respond = respond
        self.status = status
        self.body = body if body is not None else _ok()
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/render"
        self.requests.append(json.loads(request.content))
        if self.respond is not None:
            return self.respond(request)
        return httpx.Response(self.status, json=self.body)


class _ListenerSpy:
    def __init__(self) -> None:
        self.listeners: list[egress_proxy.EgressListener] = []
        self._real = egress_proxy.EgressListener

    def __call__(self, *args: Any, **kwargs: Any) -> egress_proxy.EgressListener:
        listener = self._real(*args, **kwargs)
        self.listeners.append(listener)
        return listener


class RemoteEngineTests(unittest.TestCase):
    def _scrape(
        self,
        sidecar: _Sidecar,
        *,
        settings: Settings | None = None,
        spy: _ListenerSpy | None = None,
        **request: Any,
    ) -> tuple[ScrapeSuccess | ScrapeError, WorkLease]:
        settings = settings or _settings()
        engine = RemoteEngine(httpx.MockTransport(sidecar))
        spy = spy or _ListenerSpy()
        payload = scrape_request(execution_mode="browser", **request)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(_ENGINES, {EngineName.CAMOUFOX: engine}),
            patch(
                "app.engine.browser_tier.resolve_engines",
                return_value=[EngineName.CAMOUFOX],
            ),
            patch("app.engine.remote_executor.EgressListener", spy),
        ):
            scraper = ScraperEngine(settings=settings, runtime_root=Path(tmp))
            lease = WorkLease.tracking_only(settings=settings)
            with ScrapeSession(scraper, "req-remote", lease=lease) as session:
                result = run_browser_tier(
                    payload, session, time.monotonic(), lease, settings=settings
                )
        self.assertTrue(all(listener._closed for listener in spy.listeners))  # pyright: ignore[reportPrivateUsage]
        return result, lease

    def test_camoufox_without_url_is_a_startup_error(self) -> None:
        with (
            patch.dict("os.environ", {"SCRAPE_ENGINE": "camoufox"}, clear=True),
            self.assertRaises(ValueError),
        ):
            Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        settings = _settings()
        self.assertEqual(resolve_engines(settings, "r1")[0], EngineName.CAMOUFOX)
        self.assertIsInstance(get_engine(EngineName.CAMOUFOX), RemoteEngine)
        self.assertIsInstance(get_local_engine(EngineName.BOTASAURUS), BotasaurusEngine)
        with self.assertRaises(ValueError):
            get_local_engine(EngineName.CAMOUFOX)

    def test_camoufox_config_rejects_unsafe_values_at_startup(self) -> None:
        for env in (
            {"EGRESS_BIND_HOST": "127.0.0.1"},
            {"EGRESS_BIND_HOST": "localhost"},
            {"CAMOUFOX_URL": "ftp://camoufox:8080"},
            {"CAMOUFOX_URL": "camoufox:8080"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                _settings(**env)
        _settings(CAMOUFOX_URL="https://camoufox:8443")

    def test_strategies_keep_bypass_for_the_sidecar(self) -> None:
        engine = RemoteEngine()
        self.assertEqual(
            engine.strategies(NavigationMode.AUTO, 2),
            [
                NavigationMode.GOOGLE_GET,
                NavigationMode.GOOGLE_GET_BYPASS,
                NavigationMode.GET,
            ],
        )
        self.assertEqual(
            engine.strategies(NavigationMode.GOOGLE_GET_BYPASS, 1),
            [NavigationMode.GOOGLE_GET_BYPASS] * 2,
        )

    def test_success_maps_the_render_response(self) -> None:
        sidecar = _Sidecar()
        result, lease = self._scrape(
            sidecar,
            navigation_mode="google_get",
            wait_for_selector="h1",
            cookies={"c": "3"},
        )
        assert isinstance(result, ScrapeSuccess)
        self.assertEqual(result.final_url, "https://example.com/final")
        self.assertEqual(result.status_code, 200)
        self.assertIn("text/html", (result.headers or {})["content-type"])
        self.assertEqual(result.cookies, {"a": "1"})
        self.assertEqual(
            [x.url for x in result.xhr_responses], ["https://example.com/api"]
        )
        snapshot = lease.snapshot()
        self.assertEqual(snapshot.engine, EngineName.CAMOUFOX)
        self.assertEqual(snapshot.phase_ms[WallPhase.NAVIGATE], 120)
        self.assertEqual(snapshot.phase_ms[WallPhase.WAIT], 30)
        self.assertEqual(snapshot.phase_ms[WallPhase.HARVEST], 15)
        self.assertNotIn(WallPhase.BYPASS, snapshot.phase_ms)
        sent = sidecar.requests[0]
        self.assertEqual(sent["strategy"], "google_get")
        self.assertEqual(sent["wait"]["selector"], "h1")
        self.assertEqual(sent["context"]["cookies"][0]["name"], "c")
        self.assertTrue(sent["context"]["proxy_url"].startswith("http://"))

    def test_explicit_bypass_is_sent_to_the_sidecar(self) -> None:
        sidecar = _Sidecar()
        result, _ = self._scrape(sidecar, navigation_mode="google_get_bypass")
        self.assertIsInstance(result, ScrapeSuccess)
        self.assertEqual(sidecar.requests[0]["strategy"], "google_get_bypass")

    def test_remote_bind_host_uses_a_credentialed_proxy_url(self) -> None:
        settings = _settings(EGRESS_BIND_HOST="0.0.0.0", EGRESS_ADVERTISE_HOST="api")
        sidecar = _Sidecar()
        result, _ = self._scrape(sidecar, settings=settings)
        self.assertIsInstance(result, ScrapeSuccess)
        proxy_url = sidecar.requests[0]["context"]["proxy_url"]
        self.assertIn("@api:", proxy_url)

    def test_error_kinds_map_to_timeout_and_navigation(self) -> None:
        cases = {
            "timeout": ErrorCategory.TIMEOUT,
            "navigation": ErrorCategory.NAVIGATION_ERROR,
            "crashed": ErrorCategory.NAVIGATION_ERROR,
            "overloaded": ErrorCategory.NAVIGATION_ERROR,
        }
        for kind, category in cases.items():
            with self.subTest(kind=kind):
                body: dict[str, Any] = {
                    "error": {"kind": kind, "phase": "navigate", "message": "boom"},
                    "phase_ms": {"navigate": 40},
                }
                result, lease = self._scrape(_Sidecar(body=body), max_retries=0)
                assert isinstance(result, ScrapeError)
                self.assertEqual(result.error_category, category)
                self.assertEqual(lease.snapshot().phase_ms[WallPhase.NAVIGATE], 40)

    def test_bad_replies_are_navigation_errors(self) -> None:
        for sidecar in (
            _Sidecar(status=500, body={}),
            _Sidecar(body={"html": "x", "surprise": True}),
        ):
            with self.subTest(status=sidecar.status):
                result, _ = self._scrape(sidecar, max_retries=0)
                assert isinstance(result, ScrapeError)
                self.assertEqual(result.error_category, ErrorCategory.NAVIGATION_ERROR)

    def test_overloaded_ends_the_loop_after_one_attempt(self) -> None:
        overloaded_body = {
            "error": {"kind": "overloaded", "phase": "queue"},
            "phase_ms": {},
        }
        for sidecar in (
            _Sidecar(status=429, body={}),
            _Sidecar(body=overloaded_body),
        ):
            with self.subTest(status=sidecar.status):
                with self.assertLogs(get_logger(), level="WARNING") as logs:
                    result, _ = self._scrape(
                        sidecar, navigation_mode="auto", max_retries=2
                    )
                assert isinstance(result, ScrapeError)
                self.assertEqual(result.error_category, ErrorCategory.NAVIGATION_ERROR)
                self.assertEqual(len(sidecar.requests), 1)
                self.assertIn(
                    "error_type=RenderOverloadedError", "\n".join(logs.output)
                )

    def test_refused_redirect_hop_on_a_navigation_error_is_an_egress_block(
        self,
    ) -> None:
        spy = _ListenerSpy()
        reason = "Target resolved to blocked IP address: 10.0.0.1"
        body = {"error": {"kind": "navigation", "phase": "navigate"}}

        def handler(request: httpx.Request) -> httpx.Response:
            listener = spy.listeners[-1]
            with listener._blocked_lock:  # pyright: ignore[reportPrivateUsage]
                listener._blocked["internal.test"] = reason  # pyright: ignore[reportPrivateUsage]
            return httpx.Response(200, json=body)

        sidecar = _Sidecar(respond=handler)
        result, _ = self._scrape(sidecar, spy=spy, max_retries=0)
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.VALIDATION)
        self.assertIn(reason, result.error)

    def test_credential_is_redacted_from_errors_and_logs(self) -> None:
        settings = _settings()
        probe = _Sidecar()
        self._scrape(probe, settings=settings)
        proxy_url = probe.requests[0]["context"]["proxy_url"]
        self.assertIn("@api:", proxy_url)
        spy = _ListenerSpy()

        class _Echo(_Sidecar):
            def __call__(self, request: httpx.Request) -> httpx.Response:
                url = spy.listeners[-1].proxy_url_for_remote()
                token = url.split("//")[1].split("@")[0].split(":")[1]
                message = f"proxy {url} user egress:{token}@api:1 bare {token}"
                body = {
                    "error": {
                        "kind": "navigation",
                        "phase": "navigate",
                        "message": message,
                    }
                }
                return httpx.Response(200, json=body)

        with self.assertLogs(get_logger(), level="INFO") as logs:
            result, _ = self._scrape(_Echo(), settings=settings, spy=spy, max_retries=0)
        assert isinstance(result, ScrapeError)
        token = (
            spy.listeners[0]
            .proxy_url_for_remote()
            .split("//")[1]
            .split("@")[0]
            .split(":")[1]
        )
        self.assertGreater(len(token), 20)
        self.assertNotIn(token, result.error)
        self.assertNotIn(token, "\n".join(logs.output))
        self.assertIn("[redacted]", result.error)

    def test_cloudflare_challenge_escalates_to_bypass_and_records_bypass_ms(
        self,
    ) -> None:
        challenge = (CHALLENGE_FIXTURES / "cloudflare_interstitial.html").read_text()

        def respond(request: httpx.Request) -> httpx.Response:
            if json.loads(request.content)["strategy"] == "google_get_bypass":
                return httpx.Response(
                    200,
                    json=_ok(phase_ms={"navigate": 90, "bypass": 2400, "harvest": 10}),
                )
            return httpx.Response(
                200, json=_ok(html=challenge, document={"status": 403, "headers": {}})
            )

        sidecar = _Sidecar(respond=respond)
        result, lease = self._scrape(sidecar, navigation_mode="auto", max_retries=2)
        self.assertIsInstance(result, ScrapeSuccess)
        self.assertEqual(
            [r["strategy"] for r in sidecar.requests],
            ["google_get", "google_get_bypass"],
        )
        self.assertEqual(lease.snapshot().phase_ms[WallPhase.BYPASS], 2400)

    def test_unsolved_bypass_still_ends_as_challenge_block(self) -> None:
        challenge = (CHALLENGE_FIXTURES / "cloudflare_interstitial.html").read_text()
        sidecar = _Sidecar(
            body=_ok(html=challenge, document={"status": 403, "headers": {}})
        )
        result, _ = self._scrape(sidecar, navigation_mode="auto", max_retries=2)
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        self.assertEqual(
            [r["strategy"] for r in sidecar.requests],
            ["google_get", "google_get_bypass"],
        )


class ExecutorLifecycleTests(unittest.TestCase):
    def _executor(
        self, sidecar: _Sidecar, spy: _ListenerSpy | None = None
    ) -> tuple[CamoufoxAttemptExecutor, WorkLease, _ListenerSpy]:
        settings = _settings()
        lease = WorkLease.tracking_only(settings=settings)
        spy = spy or _ListenerSpy()
        with patch("app.engine.remote_executor.EgressListener", spy):
            executor = CamoufoxAttemptExecutor(
                scrape_request(execution_mode="browser"),
                lease,
                settings,
                base_url=SIDECAR,
                transport=httpx.MockTransport(sidecar),
            )
        self.addCleanup(executor.close)
        return executor, lease, spy

    @staticmethod
    def _run(executor: CamoufoxAttemptExecutor, budget: int) -> AttemptResult:
        return executor.run(
            NavigationMode.GET,
            budget,
            defers_bypass=lambda _a: False,
            egress_check=lambda: None,
        )

    def test_reclaim_closes_the_listener(self) -> None:
        executor, lease, spy = self._executor(_Sidecar())
        self.assertFalse(spy.listeners[0]._closed)  # pyright: ignore[reportPrivateUsage]
        lease.reclaim()
        self.assertTrue(spy.listeners[0]._closed)  # pyright: ignore[reportPrivateUsage]
        executor.close()  # idempotent

    def test_constructor_failure_closes_the_listener_and_keeps_the_hook(self) -> None:
        settings = _settings()
        lease = WorkLease.tracking_only(settings=settings)
        spy = _ListenerSpy()
        with (
            patch("app.engine.remote_executor.EgressListener", spy),
            patch.object(
                egress_proxy.EgressListener,
                "proxy_url_for_remote",
                side_effect=RuntimeError("boom"),
            ),
            self.assertRaises(RuntimeError),
        ):
            CamoufoxAttemptExecutor(
                scrape_request(execution_mode="browser"),
                lease,
                settings,
                base_url=SIDECAR,
            )
        self.assertTrue(spy.listeners[0]._closed)  # pyright: ignore[reportPrivateUsage]
        lease.reclaim()  # the registered hook is a safe no-op afterwards

    def test_reclaim_registered_before_the_listener_starts(self) -> None:
        settings = _settings()
        lease = WorkLease.tracking_only(settings=settings)

        def fail(*_a: Any, **_k: Any) -> None:
            lease.reclaim()
            raise OSError("bind failed")

        with (
            patch("app.engine.remote_executor.EgressListener", fail),
            self.assertRaises(OSError),
        ):
            CamoufoxAttemptExecutor(
                scrape_request(execution_mode="browser"),
                lease,
                settings,
                base_url=SIDECAR,
            )

    def test_executor_closes_when_the_tier_fails_before_its_loop(self) -> None:
        settings = _settings()
        spy = _ListenerSpy()
        real_mark = WorkLease.mark

        def mark(self: WorkLease, phase: TimeoutPhase, **kwargs: Any) -> None:
            if phase is TimeoutPhase.WORK:
                raise RuntimeError("mark failed")
            real_mark(self, phase, **kwargs)

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                _ENGINES,
                {EngineName.CAMOUFOX: RemoteEngine(httpx.MockTransport(_Sidecar()))},
            ),
            patch("app.engine.remote_executor.EgressListener", spy),
            patch.object(WorkLease, "mark", mark),
            patch(
                "app.engine.browser_tier.resolve_engines",
                return_value=[EngineName.CAMOUFOX],
            ),
            self.assertRaises(RuntimeError),
        ):
            scraper = ScraperEngine(settings=settings, runtime_root=Path(tmp))
            lease = WorkLease.tracking_only(settings=settings)
            with ScrapeSession(scraper, "req-gap", lease=lease) as session:
                run_browser_tier(
                    scrape_request(execution_mode="browser"),
                    session,
                    time.monotonic(),
                    lease,
                    settings=settings,
                )
        self.assertTrue(spy.listeners[0]._closed)  # pyright: ignore[reportPrivateUsage]

    def test_hard_deadline_bounds_a_slow_sidecar(self) -> None:
        def slow(request: httpx.Request) -> httpx.Response:
            time.sleep(0.4)
            return httpx.Response(200, json=_ok())

        sidecar = _Sidecar(respond=slow)
        executor, _, _ = self._executor(sidecar)
        with patch("app.engine.remote_executor._HTTP_SLACK_SECONDS", -0.9):
            result = self._run(executor, 1)
        self.assertIsInstance(result.exc, TimeoutError)

    def test_budget_is_clamped_to_the_contract_maximum(self) -> None:
        sidecar = _Sidecar()
        executor, _, _ = self._executor(sidecar)
        result = self._run(executor, 500)
        self.assertIsNone(result.exc)
        self.assertEqual(sidecar.requests[0]["step_budget_s"], MAX_STEP_BUDGET_S)
