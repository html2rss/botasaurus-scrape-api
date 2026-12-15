"""Cloudflare Turnstile bypass: click the challenge checkbox once, then wait for it to clear.

Mirrors Botasaurus' `detect_and_bypass_cloudflare`. The step acts only on a positive
Cloudflare signal (interstitial title, Turnstile widget, or challenge frame), and the
click lands only inside the `challenges.cloudflare.com` frame, once per render.
"""

import asyncio
import random
import time
from collections.abc import Awaitable
from typing import Any

from playwright.async_api import Error as PlaywrightError

CHALLENGE_HOST = "challenges.cloudflare.com"
FRAME_WAIT_S = 16.0
POLL_S = 0.25
CALL_TIMEOUT_S = 5.0  # one Playwright call; the whole solve has its own budget
# Visible body text below this is a challenge shell; real pages (nav, forms, copy)
# carry far more. Cloudflare's interstitial shows well under 100 characters.
THIN_TEXT_CHARS = 200

# One round trip: interstitial title, widget present, a solved token, thin page text.
_PROBE_JS = (
    """() => ({
  interstitial: /^just a moment/i.test(document.title),
  widget: !!document.querySelector(
    '.cf-turnstile, [name="cf-turnstile-response"], script[src*="challenges.cloudflare.com"]'),
  token: [...document.querySelectorAll('[name="cf-turnstile-response"]')].some(e => e.value),
  thin: (document.body?.innerText || '').trim().length < THIN,
})""".replace("THIN", str(THIN_TEXT_CHARS))


async def solve(page: Any, context: Any, wait_s: float) -> bool:
    """Returns True when a click was made.

    Acts only on an interstitial, or on a challenge widget over a page with no real
    content. A closed or crashed page raises at once; the caller keeps rendering.
    """
    started = time.monotonic()
    deadline = started + wait_s
    clicked = False
    while time.monotonic() < deadline:
        probe = await _probe(page)
        if probe is None:  # the challenge is reloading the page
            await asyncio.sleep(POLL_S)
            continue
        frame = _challenge_frame(page)
        if not (
            probe["interstitial"] or ((probe["widget"] or frame) and probe["thin"])
        ):
            return clicked  # not a challenge page: never click
        if await _cleared(context, probe):
            return clicked
        if frame and not clicked and (point := await _checkbox_point(frame)):
            await _bounded(page.mouse.move(*point, steps=random.randint(8, 14)))
            await _bounded(page.mouse.click(*point))
            clicked = True
        elif not clicked and time.monotonic() - started > FRAME_WAIT_S:
            return clicked  # no clickable checkbox appeared in time
        await asyncio.sleep(POLL_S)
    return clicked


async def _bounded[T](call: Awaitable[T]) -> T:
    return await asyncio.wait_for(call, CALL_TIMEOUT_S)


async def _probe(page: Any) -> dict[str, bool] | None:
    try:
        return await _bounded(page.evaluate(_PROBE_JS))
    except PlaywrightError as exc:
        if "context was destroyed" in str(exc):
            return None
        raise  # closed or crashed page: end solve, harvest surfaces the error


def _challenge_frame(page: Any) -> Any | None:
    return next((f for f in page.frames if CHALLENGE_HOST in f.url), None)


async def _cleared(context: Any, probe: dict[str, bool]) -> bool:
    if probe["token"] and not probe["interstitial"]:
        return True
    cookies = await _bounded(context.cookies())
    return (
        any(c["name"] == "cf_clearance" for c in cookies) and not probe["interstitial"]
    )


async def _checkbox_point(frame: Any) -> tuple[float, float] | None:
    """The checkbox centre, or the Turnstile checkbox offset inside the iframe box."""
    try:
        box = await frame.locator("input[type=checkbox]").bounding_box(timeout=500)
        if box and box["width"] > 0:
            return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    except PlaywrightError:  # closed shadow root or not rendered yet: use the frame box
        pass
    try:
        host = await _bounded(_frame_box(frame))
    except PlaywrightError:
        return None
    if not host or host["width"] <= 0:
        return None
    return (
        host["x"] + 30 + random.randint(-5, 5),
        host["y"] + host["height"] / 2 + random.randint(-5, 5),
    )


async def _frame_box(frame: Any) -> dict[str, float] | None:
    return await (await frame.frame_element()).bounding_box()
