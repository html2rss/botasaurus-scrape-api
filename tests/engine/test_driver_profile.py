"""Driver construction keeps Chromium's profile inside the request runtime dir."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import get_settings
from app.engine import ScraperEngine
from app.engine.driver_protocol import close_driver
from app.engine.warm_pool import (
    RENDER_ARGUMENTS,
    DriverFingerprint,
    create_driver_from_fingerprint,
)
from app.schemas.response import ScrapeSuccess
from app.security.egress_proxy import driver_listener
from tests.support.factories import scrape_request
from tests.support.fakes import CaptureDriver


class DriverProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        CaptureDriver.last_init_kwargs = None

    def test_create_driver_from_fingerprint_disables_tiny_profile(self) -> None:
        payload = scrape_request(
            execution_mode="browser",
            headless=True,
            block_images=True,
            lang="en-US",
            window_size={"width": 1280, "height": 720},
        )
        fingerprint = DriverFingerprint.from_request(payload)
        profile_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

        with patch("botasaurus.browser.Driver", CaptureDriver):
            driver = create_driver_from_fingerprint(fingerprint, profile_dir)

        self.assertIsInstance(driver, CaptureDriver)
        kwargs = CaptureDriver.last_init_kwargs
        assert kwargs is not None
        self.assertEqual(kwargs["profile"], str(profile_dir))
        self.assertIs(kwargs["tiny_profile"], False)
        self.assertEqual(kwargs["headless"], fingerprint.headless)
        self.assertEqual(kwargs["block_images"], fingerprint.block_images)
        self.assertEqual(kwargs["lang"], fingerprint.lang)
        self.assertEqual(kwargs["window_size"], [1280, 720])
        self.assertIs(kwargs["remove_default_browser_check_argument"], True)

    def test_driver_routes_all_egress_through_its_listener(self) -> None:
        payload = scrape_request(
            execution_mode="browser", proxy="http://proxy.example:8080"
        )
        fingerprint = DriverFingerprint.from_request(payload)
        profile_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

        with patch("botasaurus.browser.Driver", CaptureDriver):
            driver = create_driver_from_fingerprint(fingerprint, profile_dir)
        listener = driver_listener(driver)
        self.assertIsNotNone(listener)
        assert listener is not None
        kwargs = CaptureDriver.last_init_kwargs
        assert kwargs is not None
        # The user proxy is the listener's upstream, never Chromium's.
        self.assertNotIn("proxy", kwargs)
        self.assertEqual(
            kwargs["arguments"], [*listener.chrome_arguments, *RENDER_ARGUMENTS]
        )
        self.assertIn("--proxy-bypass-list=<-loopback>", listener.chrome_arguments)
        prefs = json.loads((profile_dir / "Default" / "Preferences").read_text())
        self.assertEqual(
            prefs["webrtc"]["ip_handling_policy"], "disable_non_proxied_udp"
        )

        close_driver(driver)
        self.assertIsNone(driver_listener(driver))

    def test_browser_cold_boot_uses_fingerprint_builder(self) -> None:
        payload = scrape_request(
            execution_mode="browser",
            navigation_mode="get",
            max_retries=0,
            headless=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp)
            engine = ScraperEngine(settings=get_settings(), runtime_root=runtime_root)
            with patch("botasaurus.browser.Driver", CaptureDriver):
                result = engine.execute(payload, request_id="req-profile")

        self.assertIsInstance(result, ScrapeSuccess)
        kwargs = CaptureDriver.last_init_kwargs
        assert kwargs is not None
        self.assertIs(kwargs["tiny_profile"], False)
        profile = Path(str(kwargs["profile"]))
        self.assertTrue(str(profile).startswith(str(runtime_root)))
        self.assertIn("req-profile", str(profile))
        self.assertIn("--use-angle=swiftshader", kwargs["arguments"])

    def test_browser_timezone_falls_back_to_settings_default(self) -> None:
        settings = get_settings().model_copy(
            update={"scrape_default_timezone": "Europe/Berlin"}
        )
        cases = {None: "Europe/Berlin", "Asia/Tokyo": "Asia/Tokyo"}
        for requested, expected in cases.items():
            with (
                self.subTest(requested=requested),
                tempfile.TemporaryDirectory() as tmp,
                patch("botasaurus.browser.Driver", CaptureDriver),
                patch("app.engine.browser_tier.configure_driver") as configure,
            ):
                engine = ScraperEngine(settings=settings, runtime_root=Path(tmp))
                engine.execute(
                    scrape_request(
                        execution_mode="browser",
                        navigation_mode="get",
                        max_retries=0,
                        timezone=requested,
                    )
                )
            self.assertEqual(configure.call_args.kwargs["timezone"], expected)


if __name__ == "__main__":
    unittest.main()
