"""Camoufox BrowserBackend.

One long-lived browser, a fresh context per render (closed in `finally`). Every
context carries the request's proxy; a proxyless context would reach loopback
directly, so none is ever created. The browser itself launches with a deny proxy
so its own non-context traffic goes nowhere.

Budget: the whole render, every await inside it included, runs under one
`asyncio.timeout(step_budget_s + grace_s)`. Closing the context is bounded
separately; a context that will not close forces a browser restart.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import unquote, urlsplit

from render_contract import (
    DocumentInfo,
    PhaseMs,
    RenderError,
    RenderRequest,
    RenderResponse,
    RenderSignals,
    XhrRecord,
)
from render_contract.v1 import ErrorPhase
from sidecar import turnstile
from sidecar.redact import redact
from sidecar.routing import origin_matches, referer_for, should_block
from sidecar.settings import Settings

log = logging.getLogger("sidecar")

# Returns (browser, async closer). Injected in tests; camoucat in production.
Launcher = Callable[[], Awaitable[tuple[Any, Callable[[], Awaitable[None]]]]]

_CRASH_MARKERS = ("crash", "closed", "disconnected")
_XHR_BODY_LIMIT = 1_000_000
_XHR_READ_TIMEOUT_S = 5.0
# Left for harvest after the Turnstile wait, out of the same step budget.
_HARVEST_RESERVE_S = 1.5
_LAUNCH_TIMEOUT_S = 60.0


def launch_kwargs(settings: Settings) -> dict[str, Any]:
    """Camoufox launch options. No user_agent: Camoufox's own fingerprint stays coherent."""
    return {
        "os": "windows",  # pinned identity; the image ships only the Windows fonts
        "headless": "virtual",  # Xvfb, so WebGL exists
        "block_webrtc": True,
        "humanize": True,  # human-like pointer path for the Turnstile click
        "disable_coop": True,  # lets the click reach the cross-origin challenge frame
        "proxy": {"server": settings.deny_proxy_url},
        # Without this, loopback targets bypass the context proxy and go direct.
        "firefox_user_prefs": {"network.proxy.allow_hijacking_localhost": True},
    }


def camoucat_launcher(settings: Settings) -> Launcher:
    async def launch() -> tuple[Any, Callable[[], Awaitable[None]]]:
        from camoucat import (
            AsyncCamoucat,  # lazy: heavy, and absent from the API's environment
        )

        manager = AsyncCamoucat(**launch_kwargs(settings))
        browser = await manager.__aenter__()

        async def close() -> None:
            await manager.__aexit__(None, None, None)

        return browser, close

    return launch


def proxy_options(proxy_url: str) -> dict[str, str]:
    """Playwright proxy dict: credentials travel as username/password, never inside `server`."""
    parts = urlsplit(proxy_url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    server = f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    options = {"server": server, "bypass": ""}
    if parts.username:
        options["username"] = unquote(parts.username)
        options["password"] = unquote(parts.password or "")
    return options


def context_kwargs(request: RenderRequest) -> dict[str, Any]:
    c = request.context
    kwargs: dict[str, Any] = {"proxy": proxy_options(c.proxy_url)}
    if c.window_size:
        kwargs["viewport"] = {
            "width": c.window_size.width,
            "height": c.window_size.height,
        }
    if c.lang:
        kwargs["locale"] = c.lang
    if c.timezone:
        kwargs["timezone_id"] = c.timezone
    return kwargs


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


class _Overloaded(Exception):
    pass


class _Tracker:
    """Which phase the render is in, so a budget timeout can name it."""

    phase: ErrorPhase = "navigate"


class _PhaseError(Exception):
    def __init__(self, kind: str, phase: ErrorPhase, message: str) -> None:
        super().__init__(message)
        self.kind, self.phase = kind, phase


class CamoufoxBackend:
    def __init__(self, settings: Settings, launcher: Launcher | None = None) -> None:
        self._settings = settings
        self._launcher = launcher or camoucat_launcher(settings)
        self._browser: Any = None
        self._closer: Callable[[], Awaitable[None]] | None = None
        self._renders = 0
        self._active = 0
        self._draining = False  # no new renders; restart once the active ones finish
        self._restarting = False
        self._lock = asyncio.Lock()

    def is_healthy(self) -> bool:
        if self._restarting or self._browser is None:
            return False
        try:
            return bool(self._browser.is_connected())
        except Exception:
            return False

    async def start(self) -> None:
        async with self._lock:
            await self._launch()

    async def close(self) -> None:
        async with self._lock:
            await self._shutdown()

    async def _launch(self) -> None:
        self._browser, self._closer = await asyncio.wait_for(
            self._launcher(), _LAUNCH_TIMEOUT_S
        )
        self._renders = 0

    async def _shutdown(self) -> None:
        closer, self._closer, self._browser = self._closer, None, None
        if closer is not None:
            try:
                await asyncio.wait_for(closer(), self._settings.close_timeout_s)
            except Exception:
                log.warning("browser shutdown failed; continuing with restart")

    async def _restart(self) -> None:
        """Caller holds the lock and no render is active."""
        self._restarting = True
        try:
            await self._shutdown()
            await self._launch()
            self._draining = False
        finally:
            self._restarting = False

    async def _acquire(self) -> Any:
        async with self._lock:
            if (
                self._browser is None
                or not self.is_healthy()
                or self._renders >= self._settings.restart_after_renders
            ):
                self._draining = True
            if self._draining:
                if self._active > 0:
                    raise _Overloaded
                await self._restart()
            self._renders += 1
            self._active += 1
            return self._browser

    async def _release(self) -> None:
        async with self._lock:
            self._active -= 1
            if self._draining and self._active == 0:
                try:
                    await self._restart()
                except Exception:
                    log.warning("browser restart failed; next render retries")

    async def _close_context(self, context: Any, proxy_url: str) -> None:
        try:
            await asyncio.wait_for(context.close(), self._settings.close_timeout_s)
        except Exception as exc:
            log.warning(
                "context close failed; restarting browser: %s",
                redact(f"{type(exc).__name__}: {exc}", proxy_url),
            )
            self._draining = True

    async def render(self, request: RenderRequest) -> RenderResponse:
        proxy_url = request.context.proxy_url
        phase_ms = PhaseMs()
        bypass = request.strategy == "google_get_bypass"
        signals = RenderSignals(bypass_supported=True, bypass_attempted=bypass)

        def failure(kind: str, phase: ErrorPhase, message: str) -> RenderResponse:
            error = RenderError(
                kind=kind, phase=phase, message=redact(message, proxy_url)[:200]
            )  # type: ignore[arg-type]
            return RenderResponse(phase_ms=phase_ms, signals=signals, error=error)

        try:
            browser = await self._acquire()
        except _Overloaded:
            return failure("overloaded", "queue", "browser is restarting")
        except Exception as exc:
            return failure("crashed", "navigate", str(exc))
        tracker = _Tracker()
        context = None
        try:
            async with asyncio.timeout(request.step_budget_s + self._settings.grace_s):
                context = await browser.new_context(**context_kwargs(request))
                return await self._render_in(
                    context, request, phase_ms, signals, tracker
                )
        except _PhaseError as exc:
            return failure(exc.kind, exc.phase, str(exc))
        except TimeoutError:
            return failure("timeout", tracker.phase, "render exceeded its budget")
        except Exception as exc:
            return failure(_kind_of(exc), tracker.phase, str(exc))
        finally:
            try:
                if context is not None:
                    await self._close_context(context, proxy_url)
            finally:
                await self._release()

    async def _render_in(
        self,
        context: Any,
        request: RenderRequest,
        phase_ms: PhaseMs,
        signals: RenderSignals,
        tracker: _Tracker,
    ) -> RenderResponse:
        c = request.context
        deadline = time.monotonic() + request.step_budget_s

        def remaining_ms() -> float:
            return max((deadline - time.monotonic()) * 1000, 1.0)

        if c.cookies:
            await context.add_cookies([_cookie(x) for x in c.cookies])
        await _install_routes(context, request)
        page = await context.new_page()
        xhr_events: list[Any] = []
        if request.harvest_xhr:
            page.on(
                "response",
                lambda r: (
                    xhr_events.append(r)
                    if r.request.resource_type in ("xhr", "fetch")
                    else None
                ),
            )

        t = time.monotonic()
        try:
            response = await page.goto(
                request.url,
                wait_until=c.wait_until,
                timeout=remaining_ms(),
                referer=referer_for(request.strategy),
            )
        except Exception as exc:
            phase_ms.navigate = _ms(t)
            raise _PhaseError(_kind_of(exc), "navigate", str(exc)) from exc
        phase_ms.navigate = _ms(t)

        tracker.phase = "wait"
        t = time.monotonic()
        try:
            if request.wait:
                await page.wait_for_selector(
                    request.wait.selector,
                    timeout=min(request.wait.timeout_s * 1000, remaining_ms()),
                )
            if request.scroll:
                await page.evaluate(_SCROLL_JS)
        except Exception as exc:
            phase_ms.wait = _ms(t)
            raise _PhaseError(_kind_of(exc), "wait", str(exc)) from exc
        phase_ms.wait = _ms(t)

        if signals.bypass_attempted:
            tracker.phase = "bypass"
            t = time.monotonic()
            await _run_bypass(
                page, context, self._settings.bypass_wait_s, remaining_ms() / 1000
            )
            phase_ms.bypass = _ms(t)

        tracker.phase = "harvest"
        t = time.monotonic()
        try:
            html = await page.content()
            cookies = await context.cookies()
            xhr = (
                [await _xhr_record(r) for r in xhr_events]
                if request.harvest_xhr
                else []
            )
        except Exception as exc:
            phase_ms.harvest = _ms(t)
            raise _PhaseError(_kind_of(exc), "harvest", str(exc)) from exc
        phase_ms.harvest = _ms(t)
        return RenderResponse(
            html=html,
            final_url=page.url,
            document=DocumentInfo(
                status=response.status if response else None,
                headers=dict(response.headers) if response else {},
            ),
            xhr=xhr,
            cookies=[dict(x) for x in cookies],
            phase_ms=phase_ms,
            signals=signals,
        )


async def _run_bypass(
    page: Any, context: Any, max_wait_s: float, remaining_s: float
) -> None:
    """Best effort: a failed or timed-out solve never aborts the render, so harvest still runs."""
    wait_s = min(max_wait_s, remaining_s - _HARVEST_RESERVE_S)
    if wait_s <= 0:
        return
    try:
        await asyncio.wait_for(turnstile.solve(page, context, wait_s), wait_s)
    except Exception as exc:
        log.warning("turnstile bypass ended early: %s", type(exc).__name__)


_SCROLL_JS = "async()=>{for(let i=0;i<5;i++){window.scrollBy(0,innerHeight);await new Promise(r=>setTimeout(r,200))}}"


def _kind_of(exc: BaseException) -> str:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "timeout" in name or "timeout" in text:
        return "timeout"
    if any(m in text for m in _CRASH_MARKERS):
        return "crashed"
    return "navigation"


def _cookie(spec: Any) -> dict[str, Any]:
    cookie: dict[str, Any] = {
        "name": spec.name,
        "value": spec.value,
        "path": spec.path,
        "secure": spec.secure,
        "httpOnly": spec.http_only,
    }
    if spec.url:
        cookie["url"] = spec.url
    elif spec.domain:
        cookie["domain"] = spec.domain
    if spec.expires is not None:
        cookie["expires"] = spec.expires
    if spec.same_site:
        cookie["sameSite"] = spec.same_site
    return cookie


async def _install_routes(context: Any, request: RenderRequest) -> None:
    c = request.context
    if c.block_images or c.block_images_and_css or c.origin_headers:
        extra = c.origin_headers

        async def handle(route: Any) -> None:
            req = route.request
            if should_block(
                req.resource_type,
                block_images=c.block_images,
                block_images_and_css=c.block_images_and_css,
            ):
                await route.abort()
            elif extra and origin_matches(req.url, extra.origin):
                await route.continue_(headers={**req.headers, **extra.headers})
            else:
                await route.continue_()

        await context.route("**/*", handle)
    for (
        pattern
    ) in c.tracker_block_patterns:  # registered last, so they win over the catch-all
        await context.route(pattern, _abort)


async def _abort(route: Any) -> None:
    await route.abort()


async def _xhr_record(response: Any) -> XhrRecord:
    body: str | None
    try:
        body = (await asyncio.wait_for(response.text(), _XHR_READ_TIMEOUT_S))[
            :_XHR_BODY_LIMIT
        ]
    except Exception:
        body = None
    return XhrRecord(
        url=response.url,
        method=response.request.method,
        status=response.status,
        content_type=response.headers.get("content-type"),
        body=body,
    )
