"""Browser engines behind the browser tier.

One ``BrowserEngine`` per driver technology. ``DriverFingerprint.engine`` keys
warm spares, so a spare built by one engine is never handed to another.
Vendor imports stay function-local so tests can patch the vendor modules.
"""

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

import httpx

from app.config import Settings
from app.engine.driver_protocol import DriverProtocol, resolve_cdp_tab
from app.engine.executor import AttemptExecutor, BotasaurusAttemptExecutor
from app.engine.remote_executor import CamoufoxAttemptExecutor
from app.engine.strategies import resolve_strategies
from app.engine.work_lease import WorkLease
from app.infra.xhr_collector import XhrCollector
from app.logging_config import get_logger, log_event
from app.schemas.enums import EngineName, NavigationMode
from app.schemas.request import ScrapeRequest
from app.security.egress_proxy import EgressListener, bind_driver, seed_profile

if TYPE_CHECKING:
    from app.engine.warm_pool import DriverFingerprint

# Xvfb has no GL, so headed Chromium had no WebGL context at all (a hard
# "not a real browser" tell); headless already falls back to SwiftShader.
# Both now expose the same software WebGL renderer.
RENDER_ARGUMENTS = ("--use-angle=swiftshader", "--enable-unsafe-swiftshader")

logger = get_logger()


class BrowserEngine(Protocol):
    """Engine-specific driver lifecycle and capabilities.

    ``new_executor`` owns the per-attempt driver calls. Still Botasaurus/CDP and
    reached from ``browser_tier`` directly: ``configure_driver``.
    """

    name: EngineName

    def strategies(
        self, mode: NavigationMode, max_retries: int
    ) -> list[NavigationMode]: ...

    def create_driver(
        self, fingerprint: DriverFingerprint, spare_dir: Path
    ) -> DriverProtocol: ...

    def health_check(self, driver: DriverProtocol) -> object | None:
        """Return a truthy handle when the driver can serve a request, else ``None``."""
        ...

    def new_xhr_collector(self, target_url: str) -> XhrCollector: ...

    def new_executor(
        self,
        driver: DriverProtocol,
        collector: XhrCollector,
        lease: WorkLease,
        payload: ScrapeRequest,
    ) -> AttemptExecutor: ...


class BotasaurusEngine:
    name = EngineName.BOTASAURUS

    def strategies(
        self, mode: NavigationMode, max_retries: int
    ) -> list[NavigationMode]:
        return resolve_strategies(mode, max_retries)

    def create_driver(
        self, fingerprint: DriverFingerprint, spare_dir: Path
    ) -> DriverProtocol:
        """Build a Botasaurus Driver behind its own egress listener.

        The user's proxy becomes the listener's upstream; Botasaurus never sees
        it, so every Chromium connection passes the SSRF policy with pinned DNS.
        The profile is seeded first so WebRTC cannot send UDP around the listener.
        """
        from botasaurus.browser import Driver

        window_size = (
            [fingerprint.window_size[0], fingerprint.window_size[1]]
            if fingerprint.window_size is not None
            else None
        )
        seed_profile(spare_dir)
        listener = EgressListener(fingerprint.proxy)
        try:
            driver = Driver(
                headless=fingerprint.headless,
                enable_xvfb_virtual_display=not fingerprint.headless,
                arguments=[*listener.chrome_arguments, *RENDER_ARGUMENTS],
                profile=str(spare_dir),
                tiny_profile=False,
                block_images=fingerprint.block_images,
                block_images_and_css=fingerprint.block_images_and_css,
                wait_for_complete_page_load=fingerprint.wait_for_complete_page_load,
                user_agent=fingerprint.user_agent,
                window_size=window_size,
                lang=fingerprint.lang,
                remove_default_browser_check_argument=True,
            )
        except BaseException:
            listener.close()
            raise
        bind_driver(driver, listener)
        return cast(DriverProtocol, driver)

    def health_check(self, driver: DriverProtocol) -> object | None:
        return resolve_cdp_tab(driver)

    def new_xhr_collector(self, target_url: str) -> XhrCollector:
        return XhrCollector(target_url)

    def new_executor(
        self,
        driver: DriverProtocol,
        collector: XhrCollector,
        lease: WorkLease,
        payload: ScrapeRequest,
    ) -> AttemptExecutor:
        return BotasaurusAttemptExecutor(driver, collector, lease, payload)


class RemoteEngine:
    """Renders through the Camoufox sidecar: no driver, no warm pool, no profile.

    ``browser_tier`` tells the two engine kinds apart in one place
    (``_boot_executor``). Bypass is not served yet; it degrades to
    ``google_get`` so feed configs that request it keep working.
    """

    name = EngineName.CAMOUFOX

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def strategies(
        self, mode: NavigationMode, max_retries: int
    ) -> list[NavigationMode]:
        requested = resolve_strategies(mode, max_retries)
        if NavigationMode.GOOGLE_GET_BYPASS not in requested:
            return requested
        used: list[NavigationMode] = []
        for strategy in requested:
            mapped = (
                NavigationMode.GOOGLE_GET
                if strategy is NavigationMode.GOOGLE_GET_BYPASS
                else strategy
            )
            # Auto already tries google_get first; a second identical pass is waste.
            if mode is NavigationMode.AUTO and mapped in used:
                continue
            used.append(mapped)
        log_event(
            logger,
            logging.WARNING,
            "scrape_strategy_degraded",
            requested=NavigationMode.GOOGLE_GET_BYPASS.value,
            used=NavigationMode.GOOGLE_GET.value,
            engine=self.name.value,
        )
        return used

    def new_executor(
        self, payload: ScrapeRequest, lease: WorkLease, settings: Settings
    ) -> CamoufoxAttemptExecutor:
        if settings.camoufox_url is None:
            raise ValueError("CAMOUFOX_URL is not configured")
        executor = CamoufoxAttemptExecutor(
            payload,
            lease,
            settings,
            base_url=settings.camoufox_url,
            transport=self._transport,
        )
        lease.register_reclaim(executor.close)
        return executor


_ENGINES: dict[EngineName, BrowserEngine | RemoteEngine] = {
    EngineName.BOTASAURUS: BotasaurusEngine(),
    EngineName.CAMOUFOX: RemoteEngine(),
}


def get_engine(name: EngineName) -> BrowserEngine | RemoteEngine:
    return _ENGINES[name]


def get_local_engine(name: EngineName) -> BrowserEngine:
    """A driver-backed engine; warm spares and cold boots never target a remote one."""
    engine = get_engine(name)
    if isinstance(engine, RemoteEngine):
        raise ValueError(f"engine {name} has no driver")
    return engine


def resolve_engine_name(settings: Settings) -> EngineName:
    """Service-side engine choice for one scrape (config default until S4's sampler)."""
    return settings.default_engine


def create_driver(fingerprint: DriverFingerprint, spare_dir: Path) -> DriverProtocol:
    """``DriverFactory`` for the warm pool and boot path: dispatch on the fingerprint."""
    return get_local_engine(fingerprint.engine).create_driver(fingerprint, spare_dir)
