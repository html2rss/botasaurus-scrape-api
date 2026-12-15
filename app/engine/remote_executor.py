"""Remote attempt executor: one render through the Camoufox sidecar.

The loop in ``browser_tier`` still owns policy. This executor only translates
one attempt into a ``/v1/render`` call and the response back into an
``AttemptResult``. Egress is enforced by a per-request ``EgressListener`` whose
URL the sidecar uses as its proxy; the URL embeds a secret and is never logged.
"""

import threading
from collections.abc import Callable
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.engine.executor import AttemptResult
from app.engine.strategies import TRACKER_URL_PATTERNS
from app.engine.work_lease import WorkLease
from app.infra.cookies import scoped_cookies
from app.infra.detector import ChallengeAssessment, ChallengeDetector
from app.infra.metadata import DocumentResponse, resolve_metadata
from app.schemas.enums import NavigationMode, WallPhase
from app.schemas.request import ScrapeRequest
from app.schemas.response import ScrapeError, XhrResponse
from app.security.egress_proxy import EgressListener
from render_contract.v1 import (
    RENDER_PATH,
    BrowserContextOptions,
    CookieSpec,
    OriginHeaders,
    RenderError,
    RenderRequest,
    RenderResponse,
    WaitSpec,
    WindowSize,
)

# Sidecar time outside the step budget (queueing, serialisation) before the
# API gives up on the HTTP call itself.
_HTTP_SLACK_SECONDS = 5
_HTTP_OK = 200
_HTTP_OVERLOADED = 429


class RenderNavigationError(Exception):
    """The sidecar failed to render (navigation, crash, or a bad reply)."""


class RenderOverloadedError(Exception):
    """The sidecar refused the render because it is at capacity."""


def _render_exception(error: RenderError, proxy_url: str) -> Exception:
    detail = (error.message or error.kind).replace(proxy_url, "[redacted]")
    message = f"camoufox {error.phase} {error.kind}: {detail}"
    match error.kind:
        case "timeout":
            return TimeoutError(message)
        case "overloaded":
            return RenderOverloadedError(message)
        case _:
            return RenderNavigationError(message)


class CamoufoxAttemptExecutor:
    """Runs attempts against the sidecar; ``close`` is idempotent."""

    def __init__(
        self,
        payload: ScrapeRequest,
        lease: WorkLease,
        settings: Settings,
        *,
        base_url: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._payload = payload
        self._lease = lease
        self._settings = settings
        self._target_url = str(payload.url)
        self._last: RenderResponse | None = None
        self._close_lock = threading.Lock()
        self._closed = False
        self._client = httpx.Client(base_url=base_url, transport=transport)
        try:
            self._listener = EgressListener(
                payload.proxy,
                bind_host=settings.egress_bind_host,
                advertise_host=settings.egress_advertise_host,
            )
            self._listener.attach_request()
            self._proxy_url = self._listener.proxy_url_for_remote()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        listener = getattr(self, "_listener", None)
        try:
            if listener is not None:
                listener.close()
        finally:
            self._client.close()

    def begin_attempt(self) -> None:
        self._last = None
        self._listener.clear_blocked()

    def egress_block_reason(self) -> str | None:
        final_url = self._last.final_url if self._last else ""
        hosts = {urlparse(url).hostname or "" for url in (self._target_url, final_url)}
        return self._listener.main_frame_block(hosts - {""})

    def run(
        self,
        strategy: NavigationMode,
        budget_seconds: int,
        *,
        defers_bypass: Callable[[ChallengeAssessment], bool],
        egress_check: Callable[[], ScrapeError | None],
    ) -> AttemptResult:
        try:
            response = self._render(strategy, budget_seconds)
        except Exception as exc:
            return AttemptResult(exc=exc)
        self._last = response
        self._record_phases(response)
        if response.error is not None:
            return AttemptResult(exc=_render_exception(response.error, self._proxy_url))
        if (blocked := egress_check()) is not None:
            return AttemptResult(blocked=blocked)
        document = response.document
        meta = resolve_metadata(
            DocumentResponse(document.status, document.headers, response.final_url)
            if document.status is not None
            else None,
            response.final_url,
            self._target_url,
        )
        assessment = ChallengeDetector.detect(
            response.html, meta.status_code, headers=meta.headers
        )
        return AttemptResult(
            html=response.html,
            meta=meta,
            assessment=assessment,
            xhr=[
                XhrResponse(
                    url=record.url,
                    status_code=record.status,
                    headers={"content-type": record.content_type}
                    if record.content_type
                    else {},
                    body=record.body,
                )
                for record in response.xhr
                if record.status is not None and record.body is not None
            ],
            cookies=scoped_cookies(response.cookies, self._target_url, meta.final_url),
        )

    def inspect_failure(self) -> ChallengeAssessment | None:
        last = self._last
        try:
            return ChallengeDetector.detect(
                last.html if last else "",
                last.document.status if last else None,
                headers=last.document.headers if last else None,
            )
        except Exception:
            return None

    def _render(self, strategy: NavigationMode, budget_seconds: int) -> RenderResponse:
        request = self._request(strategy, budget_seconds)
        reply = self._client.post(
            RENDER_PATH,
            content=request.model_dump_json(),
            headers={"content-type": "application/json"},
            timeout=budget_seconds + _HTTP_SLACK_SECONDS,
        )
        if reply.status_code == _HTTP_OVERLOADED:
            raise RenderOverloadedError("camoufox sidecar overloaded")
        if reply.status_code != _HTTP_OK:
            raise RenderNavigationError(f"camoufox sidecar HTTP {reply.status_code}")
        try:
            return RenderResponse.model_validate_json(reply.content)
        except ValidationError as exc:
            raise RenderNavigationError("camoufox sidecar contract mismatch") from exc

    def _request(self, strategy: NavigationMode, budget_seconds: int) -> RenderRequest:
        payload = self._payload
        match strategy:
            case NavigationMode.GET:
                wire = "get"
            case NavigationMode.GOOGLE_GET:
                wire = "google_get"
            case _:
                raise ValueError(f"camoufox cannot run strategy {strategy.value}")
        target = urlparse(self._target_url)
        window = payload.window_size
        return RenderRequest(
            url=self._target_url,
            strategy=wire,
            step_budget_s=budget_seconds,
            wait=WaitSpec(
                selector=payload.wait_for_selector,
                timeout_s=min(payload.wait_timeout_seconds, budget_seconds),
            )
            if payload.wait_for_selector
            else None,
            scroll=payload.scroll,
            harvest_xhr=True,
            context=BrowserContextOptions(
                proxy_url=self._proxy_url,
                window_size=WindowSize(width=window.width, height=window.height)
                if window
                else None,
                lang=payload.lang,
                timezone=payload.timezone or self._settings.scrape_default_timezone,
                block_images=payload.block_images,
                block_images_and_css=payload.block_images_and_css,
                cookies=[
                    CookieSpec(name=name, value=value, url=self._target_url)
                    for name, value in (payload.cookies or {}).items()
                ],
                origin_headers=OriginHeaders(
                    origin=f"{target.scheme}://{target.netloc}",
                    headers=payload.headers,
                )
                if payload.headers
                else None,
                tracker_block_patterns=TRACKER_URL_PATTERNS
                if payload.block_trackers
                else [],
                wait_until="load"
                if payload.wait_for_complete_page_load
                else "domcontentloaded",
            ),
        )

    def _record_phases(self, response: RenderResponse) -> None:
        phases = response.phase_ms
        for phase, ms in (
            (WallPhase.NAVIGATE, phases.navigate),
            (WallPhase.WAIT, phases.wait),
            (WallPhase.BYPASS, phases.bypass),
            (WallPhase.HARVEST, phases.harvest),
        ):
            if ms > 0:
                self._lease.record(phase, ms)
