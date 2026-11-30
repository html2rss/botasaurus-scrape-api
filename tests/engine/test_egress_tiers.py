"""Both tiers map an egress-guard refusal of the page's own navigation to SSRF."""

import socket
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from app.config import get_settings
from app.engine import ScraperEngine
from app.schemas.enums import ErrorCategory
from app.schemas.response import ScrapeError, ScrapeSuccess
from app.security.egress_proxy import CHROME_ERROR_PREFIX
from tests.support.factories import scrape_request
from tests.support.fakes import FakeDriver

_HTML = "<html><body><h1>Example Domain</h1></body></html>"


def _connect_via(proxy_url: str, authority: str) -> bytes:
    host, port = proxy_url.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(f"CONNECT {authority} HTTP/1.1\r\n\r\n".encode())
        return sock.recv(65536)


class _RedirectToMetadataRequest:
    """Follows a redirect to the metadata IP through the tier's proxy."""

    def get(self, *_args: object, proxies: dict[str, str], **_kwargs: object) -> None:
        reply = _connect_via(proxies["https"], "169.254.169.254:80")
        raise RuntimeError(f"Proxy responded with non 200 code: {reply[:12]!r}")

    def close(self) -> None:
        return None


class _ProxyAwareDriver(FakeDriver):
    """Navigates through the --proxy-server the factory configured."""

    redirect_to: str | None = None
    subrequest_to: str | None = None

    def __init__(self, *args: object, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._proxy = next(
            a.split("=", 1)[1]
            for a in kwargs["arguments"]
            if a.startswith("--proxy-server=")
        )
        self.page_html = _HTML
        self.current_url = "https://example.com/"

    def get(self, *_args: object, **_kwargs: Any) -> None:
        if (sub := type(self).subrequest_to) is not None:
            _connect_via(self._proxy, sub)  # e.g. <img>; refusal must not fail page
        target = type(self).redirect_to
        if target is None:
            return
        reply = _connect_via(self._proxy, target)
        if not reply.startswith(b"HTTP/1.1 200"):
            self.current_url = f"{CHROME_ERROR_PREFIX}chromewebdata/"
            self.page_html = "<html>error page</html>"


def _run(payload_kwargs: dict[str, Any], **patches: Any) -> ScrapeSuccess | ScrapeError:
    with tempfile.TemporaryDirectory() as tmp:
        engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
        with (
            patch(
                "botasaurus.browser.Driver", patches.get("Driver", _ProxyAwareDriver)
            ),
            patch("botasaurus.request.Request", patches.get("Request", object)),
        ):
            return engine.execute(scrape_request(**payload_kwargs))


class _BlockThenUnrelatedFailureDriver(_ProxyAwareDriver):
    """Attempt 1: blocked sub-request then a crash; attempt 2: plain error page."""

    def get(self, *_args: object, **_kwargs: Any) -> None:
        self.calls = getattr(self, "calls", 0) + 1
        if self.calls == 1:
            _connect_via(self._proxy, "169.254.169.254:80")
            raise RuntimeError("navigation crashed")
        self.current_url = f"{CHROME_ERROR_PREFIX}chromewebdata/"
        self.page_html = "<html>error page</html>"


class EgressTierTests(unittest.TestCase):
    def test_previous_attempt_block_does_not_classify_later_failure(self) -> None:
        result = _run(
            {"execution_mode": "browser", "navigation_mode": "get", "max_retries": 1},
            Driver=_BlockThenUnrelatedFailureDriver,
        )
        self.assertEqual(result.diagnostics.attempts, 2)
        self.assertNotEqual(
            getattr(result, "error_category", None), ErrorCategory.VALIDATION
        )

    def test_request_tier_redirect_to_private_ip_is_ssrf_not_escalated(self) -> None:
        for mode in ("request", "auto"):
            with self.subTest(mode=mode):
                result = _run(
                    {"execution_mode": mode}, Request=_RedirectToMetadataRequest
                )
                assert isinstance(result, ScrapeError)
                self.assertEqual(result.error_category, ErrorCategory.VALIDATION)
                self.assertIn("169.254.169.254", result.error)

    def test_browser_main_frame_redirect_to_private_ip_is_ssrf(self) -> None:
        _ProxyAwareDriver.redirect_to = "127.0.0.1:4010"
        self.addCleanup(setattr, _ProxyAwareDriver, "redirect_to", None)
        result = _run(
            {"execution_mode": "browser", "navigation_mode": "get", "max_retries": 0}
        )
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.VALIDATION)
        self.assertIn("127.0.0.1", result.error)

    def test_blocked_subrequest_does_not_fail_the_page(self) -> None:
        _ProxyAwareDriver.subrequest_to = "169.254.169.254:80"
        self.addCleanup(setattr, _ProxyAwareDriver, "subrequest_to", None)
        result = _run(
            {"execution_mode": "browser", "navigation_mode": "get", "max_retries": 0}
        )
        self.assertIsInstance(result, ScrapeSuccess)


if __name__ == "__main__":
    unittest.main()
