import asyncio
import unittest
from typing import Any

from sidecar.camoufox_backend import _install_routes, context_kwargs, launch_kwargs  # pyright: ignore
from sidecar.routing import origin_matches, referer_for, should_block
from sidecar.settings import Settings

from render_contract import RenderRequest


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
