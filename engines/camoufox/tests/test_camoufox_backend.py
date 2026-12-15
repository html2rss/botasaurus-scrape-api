import asyncio
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from sidecar.camoufox_backend import (  # pyright: ignore
    _HARVEST_RESERVE_S,
    CamoufoxBackend,
    _install_routes,
    _run_bypass,
    _Tracker,
    context_kwargs,
    launch_kwargs,
)
from sidecar.routing import origin_matches, referer_for, should_block
from sidecar.settings import Settings

from render_contract import PhaseMs, RenderRequest, RenderSignals


def request(**context: Any) -> RenderRequest:
    return RenderRequest.model_validate(
        {"url": "https://a.test/", "context": {"proxy_url": "http://p:1", **context}}
    )


class LaunchKwargsTest(unittest.TestCase):
    def test_launch_hardening(self) -> None:
        k = launch_kwargs(Settings())
        self.assertEqual(k["os"], "windows")
        self.assertEqual(k["headless"], "virtual")
        self.assertIs(k["block_webrtc"], True)
        self.assertIs(k["humanize"], True)
        self.assertIs(k["disable_coop"], True)
        self.assertEqual(
            k["firefox_user_prefs"], {"network.proxy.allow_hijacking_localhost": True}
        )
        self.assertEqual(k["proxy"], {"server": "http://127.0.0.1:9"})
        self.assertNotIn("user_agent", k)

    def test_deny_proxy_is_configurable(self) -> None:
        self.assertEqual(
            launch_kwargs(Settings(deny_proxy_url="http://x:1"))["proxy"],
            {"server": "http://x:1"},
        )

    def test_control_port_default_is_not_loopback(self) -> None:
        self.assertNotIn(Settings().host, ("127.0.0.1", "localhost", "::1"))

    def test_context_always_carries_the_request_proxy(self) -> None:
        k = context_kwargs(request())
        self.assertEqual(k["proxy"], {"server": "http://p:1", "bypass": ""})
        self.assertNotIn("user_agent", k)

    def test_proxy_credentials_travel_apart_from_the_server_url(self) -> None:
        k = context_kwargs(
            request(proxy_url="http://us%40er:p%3Aw@proxy.internal:3128")
        )
        self.assertEqual(
            k["proxy"],
            {
                "server": "http://proxy.internal:3128",
                "bypass": "",
                "username": "us@er",
                "password": "p:w",
            },
        )

    def test_context_maps_window_lang_timezone(self) -> None:
        k = context_kwargs(
            request(
                window_size={"width": 800, "height": 600},
                lang="ja-JP",
                timezone="Asia/Tokyo",
            )
        )
        self.assertEqual(k["viewport"], {"width": 800, "height": 600})
        self.assertEqual((k["locale"], k["timezone_id"]), ("ja-JP", "Asia/Tokyo"))


class RoutingTest(unittest.TestCase):
    def test_block_images_by_resource_type(self) -> None:
        self.assertTrue(
            should_block("image", block_images=True, block_images_and_css=False)
        )
        self.assertFalse(
            should_block("stylesheet", block_images=True, block_images_and_css=False)
        )
        self.assertTrue(
            should_block("stylesheet", block_images=False, block_images_and_css=True)
        )
        self.assertFalse(
            should_block("image", block_images=False, block_images_and_css=False)
        )

    def test_origin_match_is_exact(self) -> None:
        self.assertTrue(origin_matches("https://a.test/x?y=1", "https://a.test"))
        self.assertFalse(origin_matches("https://sub.a.test/x", "https://a.test"))
        self.assertFalse(origin_matches("https://a.test:8443/x", "https://a.test"))
        self.assertFalse(origin_matches("http://a.test/x", "https://a.test"))
        self.assertFalse(origin_matches("https://a.test.evil.test/", "https://a.test"))

    def test_google_referrer_only_for_google_strategies(self) -> None:
        self.assertIsNone(referer_for("get"))
        self.assertEqual(referer_for("google_get"), "https://www.google.com/")
        self.assertEqual(referer_for("google_get_bypass"), "https://www.google.com/")


class FakeRoute:
    def __init__(self, url: str, resource_type: str) -> None:
        self.request = type(
            "R", (), {"url": url, "resource_type": resource_type, "headers": {"a": "1"}}
        )()
        self.action: tuple[str, dict[str, str] | None] | None = None

    async def abort(self) -> None:
        self.action = ("abort", None)

    async def continue_(self, headers: dict[str, str] | None = None) -> None:
        self.action = ("continue", headers)


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, Any]] = []

    async def route(self, pattern: str, handler: Any) -> None:
        self.routes.append((pattern, handler))


class RouteInstallTest(unittest.TestCase):
    def run_route(self, ctx: FakeContext, index: int, url: str, kind: str) -> FakeRoute:
        route = FakeRoute(url, kind)
        asyncio.run(ctx.routes[index][1](route))
        return route

    def test_images_blocked_origin_headers_added_others_untouched(self) -> None:
        ctx = FakeContext()
        req = request(
            block_images=True,
            origin_headers={"origin": "https://a.test", "headers": {"x-k": "v"}},
        )
        asyncio.run(_install_routes(ctx, req))
        self.assertEqual(
            self.run_route(ctx, 0, "https://a.test/i.png", "image").action,
            ("abort", None),
        )
        self.assertEqual(
            self.run_route(ctx, 0, "https://a.test/api", "xhr").action,
            ("continue", {"a": "1", "x-k": "v"}),
        )
        self.assertEqual(
            self.run_route(ctx, 0, "https://b.test/api", "xhr").action,
            ("continue", None),
        )

    def test_tracker_patterns_abort_and_register_last(self) -> None:
        ctx = FakeContext()
        asyncio.run(
            _install_routes(
                ctx, request(block_images=True, tracker_block_patterns=["**/t.js"])
            )
        )
        self.assertEqual([p for p, _ in ctx.routes], ["**/*", "**/t.js"])
        self.assertEqual(
            self.run_route(ctx, 1, "https://a.test/t.js", "script").action,
            ("abort", None),
        )

    def test_no_routes_when_nothing_requested(self) -> None:
        ctx = FakeContext()
        asyncio.run(_install_routes(ctx, request()))
        self.assertEqual(ctx.routes, [])


class BypassStepTest(unittest.IsolatedAsyncioTestCase):
    async def test_wait_is_the_remaining_budget_minus_the_harvest_reserve(self) -> None:
        with patch(
            "sidecar.camoufox_backend.turnstile.solve", new=AsyncMock()
        ) as solve:
            await _run_bypass("page", "ctx", 30.0, 10.0)
            solve.assert_awaited_once_with("page", "ctx", 10.0 - _HARVEST_RESERVE_S)
            solve.reset_mock()
            await _run_bypass("page", "ctx", 4.0, 10.0)
            self.assertEqual(solve.await_args.args[2], 4.0)  # pyright: ignore

    async def test_no_wait_left_skips_solve(self) -> None:
        with patch(
            "sidecar.camoufox_backend.turnstile.solve", new=AsyncMock()
        ) as solve:
            await _run_bypass("page", "ctx", 30.0, _HARVEST_RESERVE_S)
            solve.assert_not_awaited()

    async def test_solve_failure_and_hang_never_raise(self) -> None:
        async def hang(*_: Any) -> bool:
            await asyncio.sleep(10)
            return True

        with patch(
            "sidecar.camoufox_backend.turnstile.solve",
            new=AsyncMock(side_effect=RuntimeError("x")),
        ):
            await _run_bypass("page", "ctx", 30.0, 10.0)
        with patch("sidecar.camoufox_backend.turnstile.solve", new=hang):
            await _run_bypass("page", "ctx", 0.05 + _HARVEST_RESERVE_S, 10.0)

    async def test_render_still_harvests_when_solve_fails(self) -> None:
        class Page:
            url = "https://a.test/"

            def on(self, *_: Any) -> None: ...
            async def goto(self, *_: Any, **__: Any) -> None:
                return None

            async def content(self) -> str:
                return "<p>challenge</p>"

        class Context:
            async def new_page(self) -> Page:
                return Page()

            async def cookies(self) -> list[Any]:
                return []

        backend = CamoufoxBackend.__new__(CamoufoxBackend)
        backend._settings = Settings()  # pyright: ignore
        req = RenderRequest.model_validate(
            {
                "url": "https://a.test/",
                "strategy": "google_get_bypass",
                "context": {"proxy_url": "http://p:1"},
            }
        )
        phase, signals = (
            PhaseMs(),
            RenderSignals(bypass_supported=True, bypass_attempted=True),
        )
        with patch(
            "sidecar.camoufox_backend.turnstile.solve",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            out = await backend._render_in(Context(), req, phase, signals, _Tracker())  # pyright: ignore
        self.assertEqual(out.html, "<p>challenge</p>")
        self.assertIsNone(out.error)
