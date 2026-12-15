"""Cloudflare Turnstile bypass: click the challenge checkbox once, then wait for it to clear.

Mirrors Botasaurus' `detect_and_bypass_cloudflare`. The step acts only on a positive
Cloudflare signal (interstitial title, Turnstile widget, or challenge frame), and the
click lands only inside the `challenges.cloudflare.com` frame, once per render.
"""

import asyncio
import random
import time
from typing import Any

CHALLENGE_HOST = "challenges.cloudflare.com"
FRAME_WAIT_S = 16.0
POLL_S = 0.25

# One round trip: interstitial title, widget present, and a solved token.
_PROBE_JS = """() => ({
  interstitial: /^just a moment/i.test(document.title),
  widget: !!document.querySelector(
    '.cf-turnstile, [name="cf-turnstile-response"], script[src*="challenges.cloudflare.com"]'),
  token: [...document.querySelectorAll('[name="cf-turnstile-response"]')].some(e => e.value),
})"""


async def solve(page: Any, context: Any, wait_s: float) -> bool:
    """Returns True when a click was made. Never raises on a page that is not a challenge."""
    started = time.monotonic()
    deadline = started + wait_s
    clicked = False
    while time.monotonic() < deadline:
        probe = await _probe(page)
        frame = _challenge_frame(page)
        if not (probe["interstitial"] or probe["widget"] or frame):
            return clicked  # not Cloudflare: never click
        if await _cleared(context, probe):
            return clicked
        if frame and not clicked and (point := await _checkbox_point(frame)):
            await page.mouse.move(*point, steps=random.randint(8, 14))
            await page.mouse.click(*point)
            clicked = True
        elif not clicked and time.monotonic() - started > FRAME_WAIT_S:
            return clicked  # no clickable checkbox appeared in time
        await asyncio.sleep(POLL_S)
    return clicked


async def _probe(page: Any) -> dict[str, bool]:
    try:
        return await page.evaluate(_PROBE_JS)
    except Exception:  # mid-navigation: the challenge reloads the page
        return {"interstitial": True, "widget": False, "token": False}


def _challenge_frame(page: Any) -> Any | None:
    return next((f for f in page.frames if CHALLENGE_HOST in f.url), None)


async def _cleared(context: Any, probe: dict[str, bool]) -> bool:
    if probe["token"] and not probe["interstitial"]:
        return True
    cookies = await context.cookies()
    return (
        any(c["name"] == "cf_clearance" for c in cookies) and not probe["interstitial"]
    )


async def _checkbox_point(frame: Any) -> tuple[float, float] | None:
    """The checkbox centre, or the Turnstile checkbox offset inside the iframe box."""
    try:
        box = await frame.locator("input[type=checkbox]").bounding_box(timeout=500)
        if box and box["width"] > 0:
            return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    except Exception:  # closed shadow root or not rendered yet: use the frame box
        pass
    try:
        host = await (await frame.frame_element()).bounding_box()
    except Exception:
        return None
    if not host or host["width"] <= 0:
        return None
    return (
        host["x"] + 30 + random.randint(-5, 5),
        host["y"] + host["height"] / 2 + random.randint(-5, 5),
    )
