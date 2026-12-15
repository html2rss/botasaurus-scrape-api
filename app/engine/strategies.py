"""Browser navigation strategies and driver interaction helpers."""

import itertools
import json
import logging
import re
from collections.abc import Callable
from queue import Queue
from typing import Any
from urllib.parse import urlparse

from app.engine.driver_protocol import DriverProtocol, TabProtocol, resolve_cdp_tab
from app.exceptions import BrowserTabUnavailableError
from app.infra.detector import (
    UNREADABLE_SURFACE,
    ChallengeAssessment,
    ChallengeDetector,
)
from app.infra.xhr_collector import XhrCollector
from app.logging_config import get_logger, log_event
from app.schemas.enums import NavigationMode
from app.schemas.request import ScrapeRequest
from app.schemas.response import XhrResponse
from app.security.url_guard import DEFAULT_PORTS, Origin, url_origin

logger = get_logger()

_READINESS_CHUNK_SECONDS = 2

TRACKER_URL_PATTERNS: list[str] = [
    "*google-analytics.com*",
    "*googletagmanager.com*",
    "*facebook.net*",
    "*doubleclick.net*",
    "*sentry.io*",
    "*hotjar.com*",
    "*clarity.ms*",
    "*datadoghq-browser-agent.com*",
    "*segment.io*",
    "*analytics.js*",
    "*.woff",
    "*.woff2",
    "*.ttf",
]

_AUTO_STRATEGIES: tuple[NavigationMode, ...] = (
    NavigationMode.GOOGLE_GET,
    NavigationMode.GOOGLE_GET_BYPASS,
    NavigationMode.GET,
)


def resolve_strategies(mode: NavigationMode, max_retries: int) -> list[NavigationMode]:
    max_attempts = 1 + max_retries
    if mode == NavigationMode.AUTO:
        return list(_AUTO_STRATEGIES[: min(len(_AUTO_STRATEGIES), max_attempts)])
    return [mode] * max_attempts


def navigate(
    driver: DriverProtocol,
    target_url: str,
    strategy: NavigationMode,
    timeout_seconds: int,
) -> None:
    match strategy:
        case NavigationMode.GET:
            driver.get(target_url, timeout=timeout_seconds)
        case NavigationMode.GOOGLE_GET:
            driver.google_get(target_url, timeout=timeout_seconds)
        case NavigationMode.GOOGLE_GET_BYPASS:
            driver.google_get(
                target_url, bypass_cloudflare=True, timeout=timeout_seconds
            )
        case NavigationMode.AUTO:
            raise ValueError("navigation strategy must be resolved before navigate()")


def configure_driver(
    driver: DriverProtocol,
    payload: ScrapeRequest,
    target_url: str,
    collector: XhrCollector | None = None,
    timezone: str | None = None,
) -> None:
    tab = resolve_cdp_tab(driver)
    if tab is None:
        if (
            timezone is not None
            or collector is not None
            or payload.block_trackers
            or payload.headers
        ):
            raise BrowserTabUnavailableError
    else:
        if timezone is not None:
            from botasaurus_driver import cdp

            # Per-tab and kept across navigations; workers inherit it.
            tab.send(cdp.emulation.set_timezone_override(timezone))
        if collector is not None:
            try:
                collector.install(tab)
            except Exception as exc:
                log_event(
                    logger,
                    logging.WARNING,
                    "xhr_collector_install_failed",
                    error=str(exc),
                )
        if payload.block_trackers:
            tab.block_urls(TRACKER_URL_PATTERNS)
        if payload.headers:
            scope_headers_to_origin(tab, target_url, payload.headers)

    for name, value in (payload.cookies or {}).items():
        try:
            # path="/" so the cookie also reaches redirects and sibling paths.
            driver.add_cookies(
                [{"name": name, "value": value, "url": target_url, "path": "/"}]
            )
        except Exception as exc:
            log_event(
                logger,
                logging.WARNING,
                "cookie_rejected",
                host=urlparse(target_url).hostname,
                name=name,
                error=str(exc),
            )


def _origin_pattern(origin: Origin) -> str:
    scheme, host, port = origin
    authority = f"[{host}]" if ":" in host else host
    if port != DEFAULT_PORTS.get(scheme):
        authority = f"{authority}:{port}"
    return f"{scheme}://{authority}/*"


# Mirrors the checks Fetch.continueRequest applies to every header override
# (content/browser/devtools/protocol/fetch_handler.cc ValidateHeadersForRequest
# -> net::HttpUtil::IsValidHeaderName/Value and network::IsRequestHeaderSafe in
# services/network/public/cpp/header_util.cc, Chromium 156.0.8078.114). Chromium
# refuses the whole override otherwise, leaving the request paused until the
# navigation times out. The smoke browser-header probe is the canary on bumps.
_FETCH_UNSAFE_HEADERS = frozenset(
    {
        "available-dictionary",
        "content-length",
        "cookie2",
        "host",
        "keep-alive",
        "set-cookie",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_METHOD_OVERRIDE_HEADERS = frozenset(
    {"x-http-method", "x-http-method-override", "x-method-override"}
)
_FORBIDDEN_METHODS = frozenset({"connect", "trace", "track"})
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def _tokens(value: str) -> list[str]:
    """Comma-separated values, trimmed and lowercased; empty items skipped."""
    return [t.lower() for item in value.split(",") if (t := item.strip())]


def _fetch_safe(name: str, value: str) -> bool:
    lowered = name.lower()
    if (
        _HEADER_NAME.fullmatch(name) is None
        or any(c in value for c in "\0\r\n")
        or lowered in _FETCH_UNSAFE_HEADERS
        or lowered.startswith("proxy-")
    ):
        return False
    tokens = _tokens(value)
    match lowered:
        case "accept-encoding":
            # Malformed values Chromium fails to parse are not re-checked here.
            codings = {t.split(";", 1)[0].strip() for t in tokens}
            return not codings & {"dcb", "dcz", "*"}
        case "connection":
            return all(t in {"close", "keep-alive"} for t in tokens)
        case _ if lowered in _METHOD_OVERRIDE_HEADERS:
            return not set(tokens) & _FORBIDDEN_METHODS
        case _:
            return True


_RESUME_ID_BASE = 1 << 30  # clear of the vendor's command ids


class _ResumeReplies(Queue[dict[str, Any]]):
    """Reply queue that takes the replies to override resumes off the shared queue.

    Relies on two vendor internals (pinned in ``test_driver_contract``): the
    listener reads ``connection.queue`` afresh for every message, and
    websocket-client's ``WebSocketApp`` sends thread-safely (``enable_multithread``).
    ``put`` runs on the CDP listener thread. Resume replies never reach a waiter,
    so nothing blocks and no other reply is consumed; an error reply is handed
    to ``on_rejected`` with the paused request's id and the error code (the
    message may echo header values, so it is dropped).
    """

    def __init__(self, on_rejected: Callable[[str, object], None]) -> None:
        super().__init__()
        self.pending: dict[int, str] = {}
        self._on_rejected = on_rejected

    def put(
        self, item: dict[str, Any], block: bool = True, timeout: float | None = None
    ) -> None:
        reply_id = item.get("id")
        if not isinstance(reply_id, int) or reply_id < _RESUME_ID_BASE:
            super().put(item, block, timeout)
        elif (request_id := self.pending.pop(reply_id, None)) and "error" in item:
            self._on_rejected(request_id, item["error"].get("code"))


def scope_headers_to_origin(
    tab: TabProtocol, target_url: str, headers: dict[str, str]
) -> None:
    """Add ``headers`` only to requests for the origin of ``target_url``.

    Fetch pauses just the requests matching the origin pattern; the handler
    re-checks the exact origin and always resumes the request. Overrides do not
    carry over to redirect hops, so a cross-origin hop goes out without them.
    """
    from botasaurus_driver import cdp

    safe = {name: value for name, value in headers.items() if _fetch_safe(name, value)}
    if dropped := sorted(headers.keys() - safe.keys()):
        log_event(
            logger, logging.INFO, "scoped_headers_dropped", names=",".join(dropped)
        )
    origin = url_origin(target_url)
    if origin is None or not safe:
        return
    names = {name.lower() for name in safe}

    def on_paused(event: cdp.fetch.RequestPaused) -> None:
        override: list[cdp.fetch.HeaderEntry] | None = None
        try:
            if url_origin(event.request.url) == origin:
                merged = {
                    name: str(value)
                    for name, value in event.request.headers.items()
                    if name.lower() not in names
                } | safe
                override = [
                    cdp.fetch.HeaderEntry(name=name, value=value)
                    for name, value in merged.items()
                ]
        except Exception as exc:
            log_event(logger, logging.WARNING, "scoped_headers_failed", error=str(exc))
        # Runs on the CDP listener thread: waiting for the reply would deadlock.
        if override is not None:
            resume_id = next(resume_counter)
            try:
                replies.pending[resume_id] = event.request_id
                command = next(
                    cdp.fetch.continue_request(event.request_id, headers=override)
                )
                tab.websocket.send(json.dumps({"id": resume_id, **command}))
                return
            except Exception as exc:
                replies.pending.pop(resume_id, None)
                log_event(
                    logger, logging.WARNING, "scoped_headers_failed", error=str(exc)
                )
        resume_plain(event.request_id)

    def resume_plain(request_id: cdp.fetch.RequestId) -> None:
        tab.send(cdp.fetch.continue_request(request_id), wait_for_response=False)

    def on_rejected(request_id: str, code: object) -> None:
        # Chromium refused the override, so the request is still paused.
        log_event(
            logger,
            logging.WARNING,
            "scoped_headers_rejected",
            names=",".join(sorted(safe)),
            code=str(code),
        )
        try:
            resume_plain(cdp.fetch.RequestId(request_id))
        except Exception as exc:
            log_event(logger, logging.WARNING, "scoped_headers_failed", error=str(exc))

    resume_counter = itertools.count(_RESUME_ID_BASE)
    replies = _ResumeReplies(on_rejected)
    tab.queue = replies

    tab.add_handler(cdp.fetch.RequestPaused, on_paused)
    # The handler makes the next send enable Fetch for every URL first; this
    # enable follows on the same socket and narrows it to the target origin.
    # A websocket reconnect clears the vendor's enabled domains and re-sends
    # only that bare enable, so every request pauses from then on. That costs
    # latency only: the handler re-checks the origin and resumes each request.
    tab.send(
        cdp.fetch.enable(
            patterns=[
                cdp.fetch.RequestPattern(
                    url_pattern=_origin_pattern(origin),
                    request_stage=cdp.fetch.RequestStage.REQUEST,
                )
            ]
        )
    )


def _mid_wait_challenge(driver: DriverProtocol) -> ChallengeAssessment | None:
    """Probe during readiness wait. None if clean; unclean/unreadable otherwise.

    Unreadable surfaces fail closed immediately so selector waits do not burn
    remaining budget on a hostile/hung tab.
    """
    try:
        html = driver.page_html or ""
    except Exception:
        return UNREADABLE_SURFACE
    assessment = ChallengeDetector.detect(html, driver=driver)
    if assessment.is_clean:
        return None
    return assessment


def wait_for_readiness(
    driver: DriverProtocol,
    *,
    selector: str | None,
    timeout_seconds: int,
) -> ChallengeAssessment | None:
    """Wait for selector / settle; return unclean/unreadable assessment to fail closed.

    Selector waits run in ≤2s chunks so a challenge or unreadable surface fails
    closed before the full wait budget burns. Non-selector settles probe once.
    """
    if not selector:
        driver.short_random_sleep()
        return _mid_wait_challenge(driver)

    remaining = max(0, int(timeout_seconds))
    while remaining > 0:
        chunk = min(_READINESS_CHUNK_SECONDS, remaining)
        try:
            driver.wait_for_element(selector, wait=chunk)
            return None
        except Exception:
            assessment = _mid_wait_challenge(driver)
            if assessment is not None:
                return assessment
            remaining -= chunk

    driver.wait_for_element(selector, wait=0)
    return None


def apply_scrolling(driver: DriverProtocol) -> None:
    driver.scroll_to_bottom()
    driver.short_random_sleep()


def harvest_xhr(collector: XhrCollector, driver: DriverProtocol) -> list[XhrResponse]:
    # No poll: only configure_driver waits for a Tab to appear.
    tab = resolve_cdp_tab(driver, wait_seconds=0.0)
    if tab is None:
        return collector.results()
    try:
        return collector.harvest(tab)
    except Exception as exc:
        logger.debug("xhr_harvest_failed error=%s", str(exc))
        return collector.results()
