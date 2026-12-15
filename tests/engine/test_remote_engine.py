import json
import tempfile
import time
import unittest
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
    resolve_engine_name,
)
from app.engine.session import ScrapeSession
from app.engine.work_lease import WorkLease
from app.logging_config import get_logger
from app.schemas.enums import (
    EngineName,
    ErrorCategory,
    NavigationMode,
    WallPhase,
)
from app.schemas.response import ScrapeError, ScrapeSuccess
from app.security import egress_proxy
from tests.support.factories import scrape_request

SIDECAR = "http://camoufox:8080"
HTML = "<html><body><h1>Hello</h1><p>Plenty of readable text here.</p></body></html>"


def _settings(**env: str) -> Settings:
    values = {"SCRAPE_ENGINE": "camoufox", "CAMOUFOX_URL": SIDECAR, **env}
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


class _Sidecar:
    def __init__(self, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.status = status
        self.body = body if body is not None else _ok()
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/render"
        self.requests.append(json.loads(request.content))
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
        self.assertEqual(resolve_engine_name(settings), EngineName.CAMOUFOX)
        self.assertIsInstance(get_engine(EngineName.CAMOUFOX), RemoteEngine)
        self.assertIsInstance(get_local_engine(EngineName.BOTASAURUS), BotasaurusEngine)
        with self.assertRaises(ValueError):
            get_local_engine(EngineName.CAMOUFOX)

    def test_bypass_degrades_to_google_get_with_a_log(self) -> None:
        engine = RemoteEngine()
        with self.assertLogs(get_logger(), level="WARNING") as logs:
            auto = engine.strategies(NavigationMode.AUTO, 2)
            explicit = engine.strategies(NavigationMode.GOOGLE_GET_BYPASS, 1)
        self.assertEqual(auto, [NavigationMode.GOOGLE_GET, NavigationMode.GET])
        self.assertEqual(explicit, [NavigationMode.GOOGLE_GET] * 2)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("scrape_strategy_degraded", logs.output[0])
        self.assertIn("engine=camoufox", logs.output[0])
        self.assertEqual(
            engine.strategies(NavigationMode.GET, 1), [NavigationMode.GET] * 2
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

    def test_explicit_bypass_still_scrapes_as_google_get(self) -> None:
        sidecar = _Sidecar()
        result, _ = self._scrape(sidecar, navigation_mode="google_get_bypass")
        self.assertIsInstance(result, ScrapeSuccess)
        self.assertEqual(sidecar.requests[0]["strategy"], "google_get")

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

    def test_http_429_and_bad_replies_are_navigation_errors(self) -> None:
        for sidecar in (
            _Sidecar(status=429, body={}),
            _Sidecar(status=500, body={}),
            _Sidecar(body={"html": "x", "surprise": True}),
        ):
            with self.subTest(status=sidecar.status):
                result, _ = self._scrape(sidecar, max_retries=0)
                assert isinstance(result, ScrapeError)
                self.assertEqual(result.error_category, ErrorCategory.NAVIGATION_ERROR)

    def test_proxy_url_never_reaches_errors(self) -> None:
        settings = _settings(EGRESS_BIND_HOST="0.0.0.0", EGRESS_ADVERTISE_HOST="api")
        sidecar = _Sidecar()
        self._scrape(sidecar, settings=settings)
        proxy_url = sidecar.requests[0]["context"]["proxy_url"]
        leaky = _Sidecar(
            body={
                "error": {
                    "kind": "navigation",
                    "phase": "navigate",
                    "message": f"via {proxy_url}",
                }
            }
        )
        spy = _ListenerSpy()
        with self.assertLogs(get_logger(), level="INFO") as logs:
            result, _ = self._scrape(leaky, settings=settings, spy=spy, max_retries=0)
        assert isinstance(result, ScrapeError)
        live = spy.listeners[0].proxy_url_for_remote()
        credential = live.split("@")[0].split("//")[1]
        self.assertNotIn(credential, result.error)
        self.assertNotIn(credential, "\n".join(logs.output))

    def test_challenge_page_fails_closed_without_escalating_to_bypass(self) -> None:
        sidecar = _Sidecar(
            body=_ok(
                html="<html><body>Just a moment...</body></html>",
                document={"status": 403, "headers": {}},
            )
        )
        result, _ = self._scrape(sidecar, navigation_mode="auto", max_retries=2)
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.CHALLENGE_BLOCK)
        # Cloudflare would escalate to bypass locally; the sidecar has none, so
        # the next strategy is a plain get and the loop stops at the verdict.
        self.assertEqual([r["strategy"] for r in sidecar.requests], ["google_get"])
