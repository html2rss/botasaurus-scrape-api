import asyncio
import time
import unittest
from typing import Any
from unittest.mock import patch

from playwright.async_api import Error as PlaywrightError
from sidecar import turnstile

CHALLENGE = "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile"


class Mouse:
    def __init__(self) -> None:
        self.moves: list[tuple[float, float]] = []
        self.clicks: list[tuple[float, float]] = []

    async def move(self, x: float, y: float, steps: int = 1) -> None:
        self.moves.append((x, y))

    async def click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))


RAISES: Any = object()


class Box:
    def __init__(self, box: dict[str, float] | None) -> None:
        self._box = box

    async def bounding_box(self, timeout: float = 0) -> dict[str, float] | None:
        if self._box is RAISES:
            raise PlaywrightError("no checkbox")
        return self._box


class Frame:
    def __init__(self, url: str, checkbox: dict[str, float] | None = None) -> None:
        self.url = url
        self._checkbox = checkbox

    def locator(self, _selector: str) -> Box:
        return Box(RAISES if self._checkbox is None else self._checkbox)

    async def frame_element(self) -> Box:
        return Box({"x": 100, "y": 200, "width": 300, "height": 65})


class Page:
    """A page whose challenge clears `clear_after_click` once clicked (or never)."""

    def __init__(
        self,
        probe: dict[str, bool] | Exception,
        frames: list[Frame] | None = None,
        clears_on_click: bool = True,
    ) -> None:
        self.mouse = Mouse()
        self._probe = probe
        self.frames = frames or []
        self._clears = clears_on_click

    async def evaluate(self, _js: str) -> dict[str, bool]:
        if self.mouse.clicks and self._clears:
            return probe(interstitial=False, widget=True, token=True)
        if isinstance(self._probe, Exception):
            raise self._probe
        return self._probe


def probe(**flags: bool) -> dict[str, bool]:
    base = {"interstitial": False, "widget": False, "token": False, "thin": True}
    return {**base, **flags}


class Context:
    async def cookies(self) -> list[dict[str, Any]]:
        return []


def run(page: Page, wait_s: float = 2.0) -> bool:
    return asyncio.run(turnstile.solve(page, Context(), wait_s))


class TurnstileTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.object(turnstile, "POLL_S", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_non_cloudflare_page_is_never_clicked(self) -> None:
        page = Page(
            probe(thin=False),
            frames=[
                Frame(CHALLENGE, {"x": 0, "y": 0, "width": 10, "height": 10}),
                Frame("https://example.com/embed"),
            ],
        )
        self.assertFalse(run(page))
        self.assertEqual(page.mouse.clicks, [])

    def test_interstitial_clicks_the_checkbox_once_and_clears(self) -> None:
        page = Page(
            probe(interstitial=True, widget=False, token=False),
            frames=[Frame(CHALLENGE, {"x": 10, "y": 20, "width": 20, "height": 20})],
        )
        self.assertTrue(run(page))
        self.assertEqual(page.mouse.clicks, [(20, 30)])

    def test_falls_back_to_the_iframe_offset_when_checkbox_is_unreachable(self) -> None:
        page = Page(
            probe(interstitial=True, widget=False, token=False),
            frames=[Frame(CHALLENGE)],
        )
        self.assertTrue(run(page))
        ((x, y),) = page.mouse.clicks
        self.assertTrue(125 <= x <= 135 and 227 <= y <= 238)

    def test_clicks_at_most_once_when_the_challenge_stays(self) -> None:
        page = Page(
            probe(interstitial=True, widget=False, token=False),
            frames=[Frame(CHALLENGE, {"x": 0, "y": 0, "width": 10, "height": 10})],
            clears_on_click=False,
        )
        self.assertTrue(run(page, wait_s=0.3))
        self.assertEqual(len(page.mouse.clicks), 1)

    def test_already_solved_widget_is_not_clicked(self) -> None:
        page = Page(
            probe(interstitial=False, widget=True, token=True),
            frames=[Frame(CHALLENGE, {"x": 0, "y": 0, "width": 10, "height": 10})],
        )
        self.assertFalse(run(page))
        self.assertEqual(page.mouse.clicks, [])

    def test_widget_on_a_content_page_is_a_no_op(self) -> None:
        page = Page(
            probe(widget=True, thin=False),
            frames=[Frame(CHALLENGE, {"x": 0, "y": 0, "width": 10, "height": 10})],
        )
        start = time.monotonic()
        self.assertFalse(run(page))
        self.assertLess(time.monotonic() - start, 0.2)
        self.assertEqual(page.mouse.clicks, [])

    def test_bare_widget_page_is_clicked(self) -> None:
        page = Page(
            probe(widget=True),
            frames=[Frame(CHALLENGE, {"x": 0, "y": 0, "width": 10, "height": 10})],
        )
        self.assertTrue(run(page))

    def test_interstitial_with_only_a_foreign_frame_is_never_clicked(self) -> None:
        page = Page(
            probe(interstitial=True),
            frames=[
                Frame(
                    "https://example.com/embed",
                    {"x": 0, "y": 0, "width": 9, "height": 9},
                )
            ],
        )
        self.assertFalse(run(page, wait_s=0.3))
        self.assertEqual(page.mouse.clicks, [])

    def test_gives_up_when_no_checkbox_appears(self) -> None:
        page = Page(probe(interstitial=True))
        start = time.monotonic()
        with patch.object(turnstile, "FRAME_WAIT_S", 0.05):
            self.assertFalse(run(page, wait_s=5.0))
        self.assertLess(time.monotonic() - start, 1.0)

    def test_closed_page_ends_solve_with_the_error(self) -> None:
        page = Page(PlaywrightError("Target page, context or browser has been closed"))
        with self.assertRaises(PlaywrightError):
            run(page)

    def test_navigation_mid_probe_is_retried(self) -> None:
        page = Page(PlaywrightError("Execution context was destroyed"))
        self.assertFalse(run(page, wait_s=0.1))

    def test_a_hung_call_is_bounded(self) -> None:
        class Hung(Page):
            async def evaluate(self, _js: str) -> dict[str, bool]:
                await asyncio.sleep(10)
                return probe()

        with (
            patch.object(turnstile, "CALL_TIMEOUT_S", 0.05),
            self.assertRaises(TimeoutError),
        ):
            run(Hung(probe()))

    def test_wait_is_bounded_by_the_given_budget(self) -> None:
        page = Page(probe(interstitial=True, widget=False, token=False))
        start = time.monotonic()
        self.assertFalse(run(page, wait_s=0.3))
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(page.mouse.clicks, [])


if __name__ == "__main__":
    unittest.main()
