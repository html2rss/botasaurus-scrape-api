"""Browser engines behind the browser tier.

One ``BrowserEngine`` per driver technology. ``DriverFingerprint.engine`` keys
warm spares, so a spare built by one engine is never handed to another.
Vendor imports stay function-local so tests can patch the vendor modules.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from app.config import Settings
from app.engine.driver_protocol import DriverProtocol, resolve_cdp_tab
from app.engine.executor import AttemptExecutor, BotasaurusAttemptExecutor
from app.engine.work_lease import WorkLease
from app.infra.xhr_collector import XhrCollector
from app.schemas.enums import EngineName
from app.schemas.request import ScrapeRequest
from app.security.egress_proxy import EgressListener, bind_driver, seed_profile

if TYPE_CHECKING:
    from app.engine.warm_pool import DriverFingerprint

# Xvfb has no GL, so headed Chromium had no WebGL context at all (a hard
# "not a real browser" tell); headless already falls back to SwiftShader.
# Both now expose the same software WebGL renderer.
RENDER_ARGUMENTS = ("--use-angle=swiftshader", "--enable-unsafe-swiftshader")


class BrowserEngine(Protocol):
    """Engine-specific driver lifecycle and capabilities.

    ``new_executor`` owns the per-attempt driver calls. Still Botasaurus/CDP and
    reached from ``browser_tier`` directly: ``configure_driver``.
    """

    name: EngineName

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


_ENGINES: dict[EngineName, BrowserEngine] = {
    EngineName.BOTASAURUS: BotasaurusEngine(),
}


def get_engine(name: EngineName) -> BrowserEngine:
    return _ENGINES[name]


def resolve_engine_name(settings: Settings) -> EngineName:
    """Service-side engine choice for one scrape (config default until S4's sampler)."""
    return settings.default_engine


def create_driver(fingerprint: DriverFingerprint, spare_dir: Path) -> DriverProtocol:
    """``DriverFactory`` for the warm pool and boot path: dispatch on the fingerprint."""
    return get_engine(fingerprint.engine).create_driver(fingerprint, spare_dir)
