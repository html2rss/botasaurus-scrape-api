"""Remote attempt executor: one render through the Camoucat sidecar.

The loop in ``browser_tier`` still owns policy. This executor only translates
one attempt into a ``/v1/render`` call and the response back into an
``AttemptResult``. Egress is enforced by a per-request ``EgressListener`` whose
URL the sidecar uses as its proxy; the URL embeds a secret and is never logged.
"""

import threading
from collections.abc import Callable
from urllib.parse import quote, urlparse, urlsplit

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
    MAX_STEP_BUDGET_S,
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

# Sidecar time outside the step budget (its queue phase, serialisation) before
# the API gives up on the call. Each render has a hard total deadline of
# budget + slack; the lease reclaim (which calls ``close``) is the backstop.
_HTTP_SLACK_SECONDS = 10.0
_CONNECT_TIMEOUT_SECONDS = 3.0
_HTTP_OK = 200
_HTTP_OVERLOADED = 429


class RenderNavigationError(Exception):
    """The sidecar failed to render (navigation, crash, or a bad reply)."""


class RenderOverloadedError(Exception):
    """The sidecar refused the render because it is at capacity."""


def _render_exception(error: RenderError, redact: Callable[[str], str]) -> Exception:
    message = redact(
        f"camoucat {error.phase} {error.kind}: {error.message or error.kind}"
    )
    match error.kind:
        case "timeout":
            return TimeoutError(message)
        case "overloaded":
            return RenderOverloadedError(message)
        case _:
            return RenderNavigationError(message)


class CamoucatAttemptExecutor:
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
        self._base_url = base_url
        self._transport = transport
        self._last: RenderResponse | None = None
        self._close_lock = threading.Lock()
        self._closed = False
        self._inflight: httpx.Client | None = None
        self._listener: EgressListener | None = None
        # Registered first so a reclaim during construction still closes it.
        lease.register_reclaim(self.close)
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
        self._secrets = tuple(
            dict.fromkeys(
                secret
                for token in (urlsplit(self._proxy_url).password,)
                if token
                for secret in (token, quote(token, safe=""))
            )
        )

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            inflight = self._inflight
        try:
            if self._listener is not None:
                self._listener.close()
        finally:
            if inflight is not None:
                inflight.close()

    def _redact(self, text: str) -> str:
        """Strip the listener credential (and the URL carrying it) from text."""
        text = text.replace(self._proxy_url, "[redacted]")
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def begin_attempt(self) -> None:
        self._last = None
        if self._listener is not None:
            self._listener.clear_blocked()

    def egress_block_reason(self) -> str | None:
        listener = self._listener
        if listener is None:
            return None
        last = self._last
        if (
            last is not None
            and last.error is not None
            and last.error.kind == "navigation"
        ):
            # The sidecar cannot name the hop it failed on, so any host the
            # listener refused during a failed navigation explains the failure.
            return next(iter(listener.blocked.values()), None)
        final_url = last.final_url if last else ""
        hosts = {urlparse(url).hostname or "" for url in (self._target_url, final_url)}
        return listener.main_frame_block(hosts - {""})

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
        except RenderOverloadedError as exc:
            return AttemptResult(exc=exc, terminal=True)
        except Exception as exc:
            return AttemptResult(exc=exc)
        self._last = response
        self._record_phases(response)
        if response.error is not None:
            exc = _render_exception(response.error, self._redact)
            return AttemptResult(
                exc=exc, terminal=isinstance(exc, RenderOverloadedError)
            )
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
        deadline = request.step_budget_s + _HTTP_SLACK_SECONDS
        client = httpx.Client(
            base_url=self._base_url,
            transport=self._transport,
            timeout=httpx.Timeout(deadline, connect=_CONNECT_TIMEOUT_SECONDS),
        )
        with self._close_lock:
            if self._closed:
                client.close()
                raise RenderNavigationError("camoucat executor closed")
            self._inflight = client
        # Per-operation httpx timeouts never add up to a wall-clock bound.
        expired = threading.Event()

        def abort() -> None:
            expired.set()
            client.close()

        timer = threading.Timer(deadline, abort)
        timer.start()
        try:
            reply = client.post(
                RENDER_PATH,
                content=request.model_dump_json(),
                headers={"content-type": "application/json"},
            )
        except httpx.HTTPError as exc:
            if expired.is_set():
                raise TimeoutError("camoucat render exceeded its deadline") from exc
            raise
        finally:
            timer.cancel()
            with self._close_lock:
                self._inflight = None
            client.close()
        if expired.is_set():
            raise TimeoutError("camoucat render exceeded its deadline")
        if reply.status_code == _HTTP_OVERLOADED:
            raise RenderOverloadedError("camoucat sidecar overloaded")
        if reply.status_code != _HTTP_OK:
            raise RenderNavigationError(f"camoucat sidecar HTTP {reply.status_code}")
        try:
            return RenderResponse.model_validate_json(reply.content)
        except ValidationError as exc:
            raise RenderNavigationError("camoucat sidecar contract mismatch") from exc

    def _request(self, strategy: NavigationMode, budget_seconds: int) -> RenderRequest:
        payload = self._payload
        match strategy:
            case NavigationMode.GET:
                wire = "get"
            case NavigationMode.GOOGLE_GET:
                wire = "google_get"
            case NavigationMode.GOOGLE_GET_BYPASS:
                wire = "google_get_bypass"
            case _:
                raise ValueError(f"camoucat cannot run strategy {strategy.value}")
        budget = min(budget_seconds, MAX_STEP_BUDGET_S)
        target = urlparse(self._target_url)
        window = payload.window_size
        return RenderRequest(
            url=self._target_url,
            strategy=wire,
            step_budget_s=budget,
            wait=WaitSpec(
                selector=payload.wait_for_selector,
                timeout_s=min(payload.wait_timeout_seconds, budget),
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
