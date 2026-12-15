"""CamoufoxBackend lifecycle against a fake browser: budget, slots, drain, close failures."""

import asyncio
import logging
import unittest
from typing import Any

from sidecar.camoufox_backend import CamoufoxBackend
from sidecar.settings import Settings

from render_contract import RenderRequest

SECRET = "s3cr3t-pw"
PROXY = f"http://user:{SECRET}@proxy.internal:3128"


def request(**extra: Any) -> RenderRequest:
    return RenderRequest.model_validate(
        {
            "url": "http://a.test/",
            "step_budget_s": 0.2,
            "context": {"proxy_url": PROXY},
            **extra,
        }
    )


class FakeResponse:
    status = 200
    headers: dict[str, str] = {}  # noqa: RUF012


class FakePage:
    url = "http://a.test/"

    def __init__(self, ctx: FakeContext) -> None:
        self.ctx = ctx

    def on(self, *_: Any) -> None:
        pass

    async def goto(self, *_: Any, **__: Any) -> FakeResponse:
        await self.ctx.maybe_hang("goto")
        return FakeResponse()

    async def wait_for_selector(self, *_: Any, **__: Any) -> None:
        await self.ctx.maybe_hang("wait_for_selector")

    async def evaluate(self, *_: Any) -> None:
        await self.ctx.maybe_hang("evaluate")

    async def content(self) -> str:
        await self.ctx.maybe_hang("content")
        return "<p>ok</p>"


class FakeContext:
    def __init__(self, browser: FakeBrowser) -> None:
        self.browser = browser
        self.closed = False

    async def maybe_hang(self, name: str) -> None:
        if name in self.browser.hang:
            await asyncio.sleep(3600)

    async def add_cookies(self, *_: Any) -> None:
        await self.maybe_hang("add_cookies")

    async def route(self, *_: Any) -> None:
        pass

    async def new_page(self) -> FakePage:
        return FakePage(self)

    async def cookies(self) -> list[dict[str, Any]]:
        await self.maybe_hang("cookies")
        return []

    async def close(self) -> None:
        if "close" in self.browser.hang:
            await asyncio.sleep(3600)
        if self.browser.close_error:
            raise RuntimeError(f"cannot close context via {PROXY}")
        self.closed = True


class FakeBrowser:
    def __init__(self) -> None:
        self.hang: set[str] = set()
        self.close_error = False
        self.connected = True
        self.contexts: list[FakeContext] = []

    def is_connected(self) -> bool:
        return self.connected

    async def new_context(self, **_: Any) -> FakeContext:
        await asyncio.sleep(0)
        if "new_context" in self.hang:
            await asyncio.sleep(3600)
        ctx = FakeContext(self)
        self.contexts.append(ctx)
        return ctx


class Harness:
    def __init__(self, **settings: Any) -> None:
        self.browsers: list[FakeBrowser] = []
        self.shutdowns = 0
        self.settings = Settings(grace_s=0.1, close_timeout_s=0.1, **settings)
        self.backend = CamoufoxBackend(self.settings, self.launch)

    async def launch(self) -> tuple[Any, Any]:
        browser = FakeBrowser()
        self.browsers.append(browser)

        async def closer() -> None:
            self.shutdowns += 1

        return browser, closer

    @property
    def browser(self) -> FakeBrowser:
        return self.browsers[-1]


class BudgetTest(unittest.IsolatedAsyncioTestCase):
    async def test_every_await_is_bounded_and_the_slot_is_freed(self) -> None:
        cases = {
            "new_context": "navigate",
            "add_cookies": "navigate",
            "goto": "navigate",
            "wait_for_selector": "wait",
            "evaluate": "wait",
            "content": "harvest",
            "cookies": "harvest",
        }
        for name, phase in cases.items():
            with self.subTest(name):
                h = Harness()
                await h.backend.start()
                h.browser.hang.add(name)
                extra: dict[str, Any] = {
                    "wait": {"selector": "x", "timeout_s": 3600},
                    "scroll": True,
                    "context": {
                        "proxy_url": PROXY,
                        "cookies": [{"name": "a", "value": "b", "domain": "a.test"}],
                    },
                }
                result = await asyncio.wait_for(h.backend.render(request(**extra)), 5)
                self.assertIsNotNone(result.error)
                assert result.error
                self.assertEqual(result.error.kind, "timeout")
                self.assertEqual(result.error.phase, phase) if name not in (
                    "goto",
                    "wait_for_selector",
                ) else None
                self.assertEqual(h.backend._active, 0)  # pyright: ignore[reportPrivateUsage]
                self.assertTrue(all(c.closed for c in h.browser.contexts))
                self.assertNotIn(SECRET, result.model_dump_json())

    async def test_cancel_closes_context_and_frees_the_slot(self) -> None:
        h = Harness()
        await h.backend.start()
        h.browser.hang.add("content")
        task = asyncio.create_task(h.backend.render(request(step_budget_s=60)))
        while not h.browser.contexts:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(h.backend._active, 0)  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(h.browser.contexts[0].closed)

    async def test_successful_render_frees_slot_and_closes_context(self) -> None:
        h = Harness()
        await h.backend.start()
        result = await h.backend.render(request())
        self.assertIsNone(result.error)
        self.assertEqual(h.backend._active, 0)  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(h.browser.contexts[0].closed)


class RestartTest(unittest.IsolatedAsyncioTestCase):
    async def test_drain_refuses_new_renders_until_active_finish_then_restarts(
        self,
    ) -> None:
        h = Harness(restart_after_renders=1)
        await h.backend.start()
        h.browser.hang.add("content")
        first = asyncio.create_task(h.backend.render(request(step_budget_s=0.5)))
        while not h.browser.contexts:
            await asyncio.sleep(0.01)
        refused = await h.backend.render(request())
        assert refused.error
        self.assertEqual(
            (refused.error.kind, refused.error.phase), ("overloaded", "queue")
        )
        self.assertEqual(len(h.browsers), 1)  # not restarted under a running render
        await first  # times out, releases, and the last release restarts
        self.assertEqual(len(h.browsers), 2)
        self.assertTrue(h.backend.is_healthy())
        again = await h.backend.render(request())
        self.assertIsNone(again.error)

    async def test_disconnected_browser_is_replaced_on_next_render(self) -> None:
        h = Harness()
        await h.backend.start()
        h.browser.connected = False
        self.assertFalse(h.backend.is_healthy())
        result = await h.backend.render(request())
        self.assertIsNone(result.error)
        self.assertEqual(len(h.browsers), 2)
        self.assertTrue(h.backend.is_healthy())

    async def test_unhealthy_while_restarting(self) -> None:
        h = Harness()
        gate = asyncio.Event()
        original = h.launch

        async def slow() -> tuple[Any, Any]:
            if h.browsers:
                gate.set()
                await asyncio.sleep(0.2)
            return await original()

        h.backend._launcher = slow  # pyright: ignore[reportPrivateUsage]
        await h.backend.start()
        h.browser.connected = False
        task = asyncio.create_task(h.backend.render(request()))
        await gate.wait()
        self.assertFalse(h.backend.is_healthy())
        await task

    async def test_context_close_failure_forces_restart_and_logs_without_credentials(
        self,
    ) -> None:
        h = Harness()
        await h.backend.start()
        h.browser.close_error = True
        with self.assertLogs("sidecar", level=logging.WARNING) as logs:
            result = await h.backend.render(request())
        self.assertIsNone(result.error)
        self.assertEqual(len(h.browsers), 2)
        self.assertEqual(h.shutdowns, 1)
        self.assertIn("context close failed", "\n".join(logs.output))
        self.assertNotIn(SECRET, "\n".join(logs.output))

    async def test_context_close_hang_forces_restart(self) -> None:
        h = Harness()
        await h.backend.start()
        h.browser.hang.add("close")
        result = await asyncio.wait_for(h.backend.render(request()), 5)
        self.assertIsNone(result.error)
        self.assertEqual(len(h.browsers), 2)
