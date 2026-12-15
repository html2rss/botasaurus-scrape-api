"""Camoufox BrowserBackend.

One long-lived browser, a fresh context per render (closed in `finally`). Every
context carries the request's proxy; a proxyless context would reach loopback
directly, so none is ever created. The browser itself launches with a deny proxy
so its own non-context traffic goes nowhere.
"""

import asyncio
import time
from typing import Any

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
from sidecar.routing import origin_matches, referer_for, should_block
from sidecar.settings import Settings

_CRASH_MARKERS = ("crash", "closed", "disconnected")
_XHR_BODY_LIMIT = 1_000_000


def launch_kwargs(settings: Settings) -> dict[str, Any]:
    """Camoufox launch options. No user_agent: Camoufox's own fingerprint stays coherent."""
    return {
        "headless": "virtual",  # Xvfb, so WebGL exists
        "block_webrtc": True,
        "proxy": {"server": settings.deny_proxy_url},
        # Without this, loopback targets bypass the context proxy and go direct.
        "firefox_user_prefs": {"network.proxy.allow_hijacking_localhost": True},
    }


def context_kwargs(request: RenderRequest) -> dict[str, Any]:
    c = request.context
    kwargs: dict[str, Any] = {"proxy": {"server": c.proxy_url, "bypass": ""}}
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


class _PhaseError(Exception):
    def __init__(self, kind: str, phase: ErrorPhase, message: str) -> None:
        super().__init__(message)
        self.kind, self.phase = kind, phase


class CamoufoxBackend:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._manager: Any = None
        self._browser: Any = None
        self._renders = 0
        self._active = 0
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        async with self._lock:
            await self._launch()

    async def close(self) -> None:
        async with self._lock:
            await self._shutdown()

    async def _launch(self) -> None:
        from camoucat import (
            AsyncCamoucat,
        )  # lazy: heavy, and absent from the API's environment

        self._manager = AsyncCamoucat(**launch_kwargs(self._settings))
        self._browser = await self._manager.__aenter__()
        self._renders = 0

    async def _shutdown(self) -> None:
        manager, self._manager, self._browser = self._manager, None, None
        if manager is not None:
            try:
                await manager.__aexit__(None, None, None)
            except Exception:
                pass

    async def _acquire(self) -> Any:
        async with self._lock:
            dead = self._browser is None or not self._browser.is_connected()
            worn = (
                self._renders >= self._settings.restart_after_renders
                and self._active == 0
            )
            if dead or worn:
                await self._shutdown()
                await self._launch()
            self._renders += 1
            self._active += 1
            return self._browser

    async def render(self, request: RenderRequest) -> RenderResponse:
        phase_ms = PhaseMs()
        bypass = request.strategy == "google_get_bypass"
        signals = RenderSignals(bypass_supported=False, bypass_attempted=bypass)
        try:
            browser = await self._acquire()
        except Exception as exc:
            return RenderResponse(
                phase_ms=phase_ms,
                signals=signals,
                error=RenderError(
                    kind="crashed", phase="navigate", message=str(exc)[:200]
                ),
            )
        context = None
        try:
            context = await browser.new_context(**context_kwargs(request))
            return await self._render_in(context, request, phase_ms, signals)
        except _PhaseError as exc:
            return RenderResponse(
                phase_ms=phase_ms,
                signals=signals,
                error=RenderError(
                    kind=exc.kind, phase=exc.phase, message=str(exc)[:200]
                ),  # type: ignore[arg-type]
            )
        except Exception as exc:
            return RenderResponse(
                phase_ms=phase_ms,
                signals=signals,
                error=RenderError(
                    kind=_kind_of(exc), phase="navigate", message=str(exc)[:200]
                ),
            )
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            async with self._lock:
                self._active -= 1

    async def _render_in(
        self,
        context: Any,
        request: RenderRequest,
        phase_ms: PhaseMs,
        signals: RenderSignals,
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

        t = time.monotonic()
        try:
            if request.wait:
                await page.wait_for_selector(
                    request.wait.selector,
                    timeout=min(request.wait.timeout_s * 1000, remaining_ms()),
                )
            if request.scroll:
                await page.evaluate(
                    "async()=>{for(let i=0;i<5;i++){window.scrollBy(0,innerHeight);await new Promise(r=>setTimeout(r,200))}}"
                )
        except Exception as exc:
            phase_ms.wait = _ms(t)
            raise _PhaseError(_kind_of(exc), "wait", str(exc)) from exc
        phase_ms.wait = _ms(t)

        if signals.bypass_attempted:
            t = time.monotonic()
            await asyncio.sleep(
                min(self._settings.bypass_settle_s, remaining_ms() / 1000)
            )
            phase_ms.bypass = _ms(t)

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
        body = (await response.text())[:_XHR_BODY_LIMIT]
    except Exception:
        body = None
    return XhrRecord(
        url=response.url,
        method=response.request.method,
        status=response.status,
        content_type=response.headers.get("content-type"),
        body=body,
    )
