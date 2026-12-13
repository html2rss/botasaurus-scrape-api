"""Both tiers map an egress-guard refusal of the page's own navigation to SSRF."""

import socket
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

from app.config import get_settings
from app.engine import ScraperEngine
from app.schemas.enums import ErrorCategory
from app.schemas.response import ScrapeError, ScrapeSuccess
from tests.support.factories import scrape_request
from tests.support.fakes import FakeDriver, FakeDriverTab, FakeHttpResponse

CHROME_ERROR_PREFIX = "chrome-error://"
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


class _PlainHttpRedirectRequest:
    """tls-client returning the proxy's 403 for a plain-http redirect hop."""

    def get(
        self, *_args: object, proxies: dict[str, str], **_kwargs: object
    ) -> FakeHttpResponse:
        host, port = proxies["http"].removeprefix("http://").split(":")
        with socket.create_connection((host, int(port)), timeout=5) as sock:
            sock.sendall(b"GET http://169.254.169.254/ HTTP/1.1\r\n\r\n")
            status = int(sock.recv(65536).split(b" ", 2)[1])
        return FakeHttpResponse(
            text="", status_code=status, headers={}, url="http://169.254.169.254/"
        )

    def close(self) -> None:
        return None


class _LaterHopToMetadataRequest:
    """First hop redirects on-site; the second hop is refused by the egress proxy."""

    hops: ClassVar[list[str]] = []

    def get(
        self, url: str, /, *, proxies: dict[str, str], **_kwargs: object
    ) -> FakeHttpResponse:
        type(self).hops.append(url)
        if len(type(self).hops) == 1:
            return FakeHttpResponse(
                text="",
                status_code=302,
                headers={"Location": "/next"},
                url=url,
            )
        reply = _connect_via(proxies["https"], "169.254.169.254:80")
        raise RuntimeError(f"Proxy responded with non 200 code: {reply[:12]!r}")

    def close(self) -> None:
        return None


class _RecordingTab(FakeDriverTab):
    def __init__(self) -> None:
        self.handlers: dict[str, Callable[..., None]] = {}

    def add_handler(self, event_type: type[Any], handler: Any, /) -> None:
        self.handlers[event_type.__name__] = handler

    def send(self, cdp_obj: Any, /, *, wait_for_response: bool = True) -> Any:
        del wait_for_response
        if next(cdp_obj).get("method") != "Page.getFrameTree":
            return None
        try:
            cdp_obj.send({"frameTree": {"frame": {"id": "MAIN"}}})
        except StopIteration as exc:
            return exc.value
        return None


def _main_frame_event(url: str) -> object:
    kind = type("T", (), {"value": "Document"})()
    request = type("Q", (), {"url": url})()
    return type(
        "E",
        (),
        {
            "request_id": "L1",
            "loader_id": "L1",
            "frame_id": "MAIN",
            "request": request,
            "type_": kind,
        },
    )()


class _ProxyAwareDriver(FakeDriver):
    """Navigates through the --proxy-server the factory configured."""

    redirect_to: str | None = None
    subrequest_to: str | None = None
    fail_main_frame: bool = False

    def __init__(self, *args: object, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._proxy = next(
            a.split("=", 1)[1]
            for a in kwargs["arguments"]
            if a.startswith("--proxy-server=")
        )
        self.page_html = _HTML
        self.current_url = "https://example.com/"
        self.tab = _RecordingTab()
        self._tab = self.tab

    def _navigated(self, url: str) -> None:
        handler = self.tab.handlers.get("RequestWillBeSent")
        if handler is not None:
            handler(_main_frame_event(url))

    def get(self, *_args: object, **_kwargs: Any) -> None:
        self._navigated("https://example.com/")
        if (sub := type(self).subrequest_to) is not None:
            _connect_via(self._proxy, sub)  # e.g. <img>; refusal must not fail page
        if type(self).fail_main_frame:
            self.current_url = f"{CHROME_ERROR_PREFIX}chromewebdata/"
            self.page_html = "<html>error page</html>"
        target = type(self).redirect_to
        if target is None:
            return
        self._navigated(f"https://{target}/")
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
    def test_request_tier_proxy_403_response_on_redirect_is_ssrf(self) -> None:
        for mode in ("request", "auto"):
            with self.subTest(mode=mode):
                result = _run(
                    {"execution_mode": mode}, Request=_PlainHttpRedirectRequest
                )
                assert isinstance(result, ScrapeError)
                self.assertEqual(result.error_category, ErrorCategory.VALIDATION)
                self.assertIn("169.254.169.254", result.error)

    def test_blocked_subrequest_with_unrelated_main_frame_failure_is_not_ssrf(
        self,
    ) -> None:
        _ProxyAwareDriver.subrequest_to = "169.254.169.254:80"
        _ProxyAwareDriver.fail_main_frame = True
        self.addCleanup(setattr, _ProxyAwareDriver, "subrequest_to", None)
        self.addCleanup(setattr, _ProxyAwareDriver, "fail_main_frame", False)
        result = _run(
            {"execution_mode": "browser", "navigation_mode": "get", "max_retries": 0}
        )
        self.assertNotEqual(
            getattr(result, "error_category", None), ErrorCategory.VALIDATION
        )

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

    def test_request_tier_block_on_a_later_hop_is_ssrf(self) -> None:
        _LaterHopToMetadataRequest.hops = []
        result = _run({"execution_mode": "request"}, Request=_LaterHopToMetadataRequest)
        assert isinstance(result, ScrapeError)
        self.assertEqual(result.error_category, ErrorCategory.VALIDATION)
        self.assertIn("169.254.169.254", result.error)
        self.assertEqual(
            _LaterHopToMetadataRequest.hops,
            ["https://example.com/", "https://example.com/next"],
        )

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
