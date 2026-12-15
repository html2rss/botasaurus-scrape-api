import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Settings
from app.engine import ScraperEngine
from app.engine.browser_tier import run_browser_tier
from app.engine.engines import BotasaurusEngine, get_engine, resolve_engine_name
from app.engine.session import ScrapeSession
from app.engine.warm_pool import DriverFingerprint
from app.engine.work_lease import WorkLease
from app.schemas.enums import EngineName
from app.schemas.response import ScrapeSuccess
from tests.support.factories import scrape_request
from tests.support.fakes import CaptureDriver


class EngineSeamTests(unittest.TestCase):
    def test_default_engine_resolves_to_botasaurus(self) -> None:
        with patch.dict("os.environ", clear=True):
            name = resolve_engine_name(Settings(_env_file=None))  # pyright: ignore[reportCallIssue]
        self.assertEqual(name, EngineName.BOTASAURUS)
        self.assertIsInstance(get_engine(name), BotasaurusEngine)

    def test_scrape_engine_env_is_parsed(self) -> None:
        with patch.dict("os.environ", {"SCRAPE_ENGINE": "botasaurus"}, clear=True):
            settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        self.assertEqual(settings.default_engine, EngineName.BOTASAURUS)
        with (
            patch.dict("os.environ", {"SCRAPE_ENGINE": "nope"}, clear=True),
            self.assertRaises(ValueError),
        ):
            Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    def test_fingerprint_carries_engine(self) -> None:
        fp = DriverFingerprint.from_request(
            scrape_request(execution_mode="browser"), EngineName.BOTASAURUS
        )
        self.assertEqual(fp.engine, EngineName.BOTASAURUS)


class LeaseEngineTests(unittest.TestCase):
    def test_browser_tier_sets_engine_even_when_aborted_before_boot(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=settings, runtime_root=Path(tmp))
            lease = WorkLease.tracking_only(settings=settings)
            lease.reclaim()
            session = ScrapeSession(engine=engine, request_id="req-abort", lease=lease)
            with session:
                run_browser_tier(
                    scrape_request(execution_mode="browser"),
                    session,
                    0.0,
                    lease,
                    settings=settings,
                )
        self.assertEqual(lease.snapshot().engine, EngineName.BOTASAURUS)

    def test_browser_scrape_sets_engine_and_request_tier_leaves_it_none(self) -> None:
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=settings, runtime_root=Path(tmp))
            browser_lease = WorkLease.tracking_only(settings=settings)
            with patch("botasaurus.browser.Driver", CaptureDriver):
                result = engine.execute(
                    scrape_request(
                        execution_mode="browser", navigation_mode="get", max_retries=0
                    ),
                    request_id="req-browser",
                    lease=browser_lease,
                )
            self.assertIsInstance(result, ScrapeSuccess)
            self.assertEqual(browser_lease.snapshot().engine, EngineName.BOTASAURUS)

            request_lease = WorkLease.tracking_only(settings=settings)
            ok = ScrapeSuccess.model_construct()
            with patch("app.engine.orchestrator.run_request_tier", return_value=ok):
                engine.execute(
                    scrape_request(execution_mode="request"),
                    request_id="req-request",
                    lease=request_lease,
                )
            self.assertIsNone(request_lease.snapshot().engine)


if __name__ == "__main__":
    unittest.main()
