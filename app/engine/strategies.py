"""Browser navigation strategies and driver interaction helpers."""

import logging
import re
from urllib.parse import urlparse

from app.engine.driver_protocol import DriverProtocol, TabProtocol, resolve_cdp_tab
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
    if tab is not None:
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


# Fetch.continueRequest refuses these ("Unsafe header", Chromium 14x), and a
# refused override leaves the request paused until the navigation times out.
_FETCH_UNSAFE_HEADERS = frozenset(
    {
        "content-length",
        "cookie2",
        "host",
        "keep-alive",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def _fetch_safe(name: str, value: str) -> bool:
    lowered = name.lower()
    return (
        _HEADER_NAME.fullmatch(name) is not None
        and lowered not in _FETCH_UNSAFE_HEADERS
        and not lowered.startswith("proxy-")
        and not any(c in value for c in "\0\r\n")
    )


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
            logger.debug("scoped_headers_failed error=%s", exc)
        # Runs on the CDP listener thread: waiting for the reply would deadlock.
        tab.send(
            cdp.fetch.continue_request(event.request_id, headers=override),
            wait_for_response=False,
        )

    tab.add_handler(cdp.fetch.RequestPaused, on_paused)
    # The handler makes the next send enable Fetch for every URL first; this
    # enable follows on the same socket and narrows it to the target origin.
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
    tab = resolve_cdp_tab(driver)
    if tab is None:
        return collector.results()
    try:
        return collector.harvest(tab)
    except Exception as exc:
        logger.debug("xhr_harvest_failed error=%s", str(exc))
        return collector.results()
