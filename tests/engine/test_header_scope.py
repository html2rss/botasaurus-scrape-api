"""Extra request headers reach only the origin of the requested URL."""

import tempfile
import unittest
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from app.config import get_settings
from app.engine import ScraperEngine
from app.engine.driver_protocol import DriverProtocol
from app.engine.strategies import _ResumeReplies, configure_driver  # pyright: ignore[reportPrivateUsage]
from app.schemas.enums import ErrorCategory, TimeoutPhase
from app.schemas.response import ScrapeError, ScrapeSuccess
from tests.support.factories import scrape_request
from tests.support.fakes import (
    FakeHttpResponse,
    InstrumentedDriver,
    RoutedFakeRequest,
    routed_request_cls,
)

TARGET = "https://example.com/feed"
HEADERS = {"X-Api-Key": "secret", "Accept-Language": "en"}


def _driver_for(
    headers: dict[str, str] | None, target: str = TARGET
) -> InstrumentedDriver:
    driver = InstrumentedDriver()
    payload = scrape_request(url=target, headers=headers)
    configure_driver(cast(DriverProtocol, driver), payload, target)
    return driver


class BrowserHeaderScopeTests(unittest.TestCase):
    def test_same_origin_request_gets_headers_merged_case_insensitively(self) -> None:
        driver = _driver_for(HEADERS)

        sent = driver.tab.pause(
            "https://example.com/api/items?page=2",
            {"accept-language": "fr", "Accept": "*/*"},
        )

        self.assertEqual(
            sent,
            {"Accept": "*/*", "X-Api-Key": "secret", "Accept-Language": "en"},
        )

    def test_interception_is_limited_to_the_target_origin(self) -> None:
        self.assertEqual(
            _driver_for(HEADERS).state.fetch_patterns, [["https://example.com/*"]]
        )
        self.assertEqual(
            _driver_for(HEADERS, "http://example.com:8080/x").state.fetch_patterns,
            [["http://example.com:8080/*"]],
        )

    def test_cross_origin_subresource_is_continued_without_headers(self) -> None:
        driver = _driver_for(HEADERS)

        self.assertIsNone(driver.tab.pause("https://cdn.tracker.test/app.js"))
        self.assertIsNone(driver.tab.pause("https://example.com.evil.test/"))

    def test_cross_origin_redirect_hop_is_continued_without_headers(self) -> None:
        driver = _driver_for(HEADERS)

        for hop in (
            "https://www.example.com/feed",
            "http://example.com/feed",
            "https://example.com:8443/feed",
        ):
            with self.subTest(hop=hop):
                self.assertIsNone(driver.tab.pause(hop))

    def test_headers_chromium_refuses_are_dropped_not_left_paused(self) -> None:
        driver = _driver_for(
            {
                "Host": "x.test",
                "Transfer-Encoding": "chunked",
                "Proxy-Authorization": "x",
                "Bad Name": "x",
                "X-Split": "a\r\nb",
                "X-Api-Key": "secret",
            }
        )

        self.assertEqual(driver.tab.pause(TARGET), {"X-Api-Key": "secret"})
        self.assertEqual(_driver_for({"Host": "x.test"}).state.fetch_patterns, [])

    def test_rejected_override_resumes_plain_and_logs_names_only(self) -> None:
        driver = _driver_for(HEADERS)
        driver.tab.reject_overrides = True

        with self.assertLogs("botasaurus_scrape_api", level="WARNING") as logs:
            self.assertIsNone(driver.tab.pause(TARGET))

        self.assertEqual(len(driver.tab.rejected), 1)
        self.assertNotIn("headers", driver.tab.continued[-1])
        output = "\n".join(logs.output)
        self.assertIn("scoped_headers_rejected", output)
        self.assertIn("Accept-Language,X-Api-Key", output)
        self.assertNotIn("secret", output)

    def test_other_replies_pass_through_the_resume_queue(self) -> None:
        replies = _ResumeReplies(lambda request_id, code: None)
        reply: dict[str, Any] = {"id": 7, "result": {}}

        replies.put(reply)

        self.assertIs(replies.get_nowait(), reply)

    def test_no_interception_without_headers(self) -> None:
        no_headers: tuple[dict[str, str] | None, ...] = (None, {})
        for headers in no_headers:
            with self.subTest(headers=headers):
                driver = _driver_for(headers)
                self.assertEqual(driver.state.fetch_patterns, [])
                self.assertEqual(driver.tab.paused_handlers, [])


def _kept(name: str, value: str) -> bool:
    """Whether the browser tier still overrides ``name: value`` on the target."""
    sent = _driver_for({name: value, "X-Ok": "1"}).tab.pause(TARGET)
    assert sent is not None and sent["X-Ok"] == "1"
    return name in sent


class ChromiumUnsafeHeaderRuleTests(unittest.TestCase):
    """One test per rule of Chromium's ``network::IsRequestHeaderSafe``."""

    def test_unsafe_names_are_dropped(self) -> None:
        for name in (
            "Content-Length",
            "Host",
            "Trailer",
            "TE",
            "Upgrade",
            "Cookie2",
            "Keep-Alive",
            "Transfer-Encoding",
            "Set-Cookie",
            "Available-Dictionary",
        ):
            with self.subTest(name=name):
                self.assertFalse(_kept(name, "x"))

    def test_accept_encoding_may_not_negotiate_dictionaries_or_wildcards(
        self,
    ) -> None:
        self.assertTrue(_kept("Accept-Encoding", "gzip, br"))
        for value in ("gzip, dcb", "dcz;q=0.5", "*"):
            with self.subTest(value=value):
                self.assertFalse(_kept("Accept-Encoding", value))

    def test_connection_allows_only_close_and_keep_alive(self) -> None:
        self.assertTrue(_kept("Connection", "close"))
        self.assertTrue(_kept("Connection", "Keep-Alive, close"))
        self.assertFalse(_kept("Connection", "upgrade"))
        self.assertFalse(_kept("Connection", "close, X-Api-Key"))

    def test_proxy_prefixed_names_are_dropped(self) -> None:
        self.assertFalse(_kept("Proxy-Authorization", "x"))
        self.assertFalse(_kept("proxy-connection", "x"))

    def test_method_overrides_may_not_name_forbidden_methods(self) -> None:
        for name in ("X-HTTP-Method", "X-HTTP-Method-Override", "X-Method-Override"):
            with self.subTest(name=name):
                self.assertTrue(_kept(name, "PATCH"))
                self.assertFalse(_kept(name, "trace"))
                self.assertFalse(_kept(name, "GET, CONNECT"))
                self.assertFalse(_kept(name, "TRACK"))

    def test_invalid_names_and_values_are_dropped(self) -> None:
        self.assertFalse(_kept("Bad Name", "x"))
        self.assertFalse(_kept("X-Split", "a\r\nb"))
        self.assertFalse(_kept("X-Nul", "a\0b"))


def _redirect(url: str, location: str | list[str]) -> FakeHttpResponse:
    return FakeHttpResponse(
        text="", status_code=302, headers={"Location": location}, url=url
    )


def _page(url: str) -> FakeHttpResponse:
    return FakeHttpResponse(
        text="<html><body><h1>Example Domain</h1></body></html>",
        status_code=200,
        headers={"content-type": "text/html"},
        url=url,
    )


def _cookie(name: str, value: str, domain: str) -> Cookie:
    return Cookie(
        0, name, value, None, False, domain, True, True, "/", True,
        False, None, False, None, None, {},
    )  # fmt: skip


class RequestTierHeaderScopeTests(unittest.TestCase):
    def _execute(
        self, request_cls: type[RoutedFakeRequest], **fields: object
    ) -> ScrapeSuccess:
        payload = scrape_request(url=TARGET, execution_mode="request", **fields)
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            with patch("botasaurus.request.Request", request_cls):
                result = engine.execute(payload)
        self.assertIsInstance(result, ScrapeSuccess)
        assert isinstance(result, ScrapeSuccess)
        return result

    def test_headers_follow_same_origin_hops_only(self) -> None:
        first = _redirect(TARGET, "/moved")
        first.cookies.set_cookie(_cookie("earned", "1", ".example.com"))
        request_cls = routed_request_cls(
            {
                TARGET: first,
                "https://example.com/moved": _redirect(
                    "https://example.com/moved", "https://www.example.com/feed"
                ),
                "https://www.example.com/feed": _page("https://www.example.com/feed"),
            }
        )

        result = self._execute(request_cls, headers=HEADERS, cookies={"sid": "abc"})

        self.assertEqual(result.final_url, "https://www.example.com/feed")
        hops = {url: kwargs for url, kwargs in request_cls.calls}
        self.assertEqual(
            list(hops),
            [TARGET, "https://example.com/moved", "https://www.example.com/feed"],
        )
        for url in (TARGET, "https://example.com/moved"):
            self.assertEqual(hops[url]["cookies"], {"sid": "abc"})
            self.assertEqual(hops[url]["headers"]["X-Api-Key"], "secret")
            self.assertFalse(hops[url]["allow_redirects"])
        off_origin = hops["https://www.example.com/feed"]
        self.assertIsNone(off_origin["cookies"])
        self.assertEqual(off_origin["headers"], {"Cookie": "earned=1"})
        self.assertEqual(result.cookies, {"earned": "1"})

    def test_redirect_to_non_http_scheme_is_not_followed(self) -> None:
        request_cls = routed_request_cls(
            {TARGET: _redirect(TARGET, "ftp://example.com:21/")}
        )
        payload = scrape_request(url=TARGET, execution_mode="request")
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            with patch("botasaurus.request.Request", request_cls):
                result = engine.execute(payload)

        self.assertIsInstance(result, ScrapeError)
        self.assertEqual([url for url, _ in request_cls.calls], [TARGET])

    def _execute_error(
        self, request_cls: type[RoutedFakeRequest], budget: list[int] | None = None
    ) -> ScrapeError:
        payload = scrape_request(url=TARGET, execution_mode="request")
        with tempfile.TemporaryDirectory() as tmp:
            engine = ScraperEngine(settings=get_settings(), runtime_root=Path(tmp))
            with (
                patch("botasaurus.request.Request", request_cls),
                patch(
                    "app.engine.request_tier.remaining_total_seconds",
                    side_effect=budget or [30] * 20,
                ),
            ):
                result = engine.execute(payload)
        self.assertIsInstance(result, ScrapeError)
        assert isinstance(result, ScrapeError)
        return result

    def test_first_location_wins_when_the_header_repeats(self) -> None:
        moved = "https://example.com/moved"
        request_cls = routed_request_cls(
            {TARGET: _redirect(TARGET, ["/moved", "/elsewhere"]), moved: _page(moved)}
        )

        result = self._execute(request_cls)

        self.assertEqual(result.final_url, moved)

    def test_redirect_chain_stops_after_ten_hops(self) -> None:
        request_cls = routed_request_cls({TARGET: _redirect(TARGET, TARGET)})

        result = self._execute_error(request_cls)

        self.assertEqual(len(request_cls.calls), 11)
        self.assertIn("Exceeded 10 redirects", result.error)

    def test_budget_running_out_mid_chain_is_a_timeout(self) -> None:
        moved = "https://example.com/moved"
        request_cls = routed_request_cls(
            {TARGET: _redirect(TARGET, "/moved"), moved: _page(moved)}
        )

        result = self._execute_error(request_cls, budget=[30, 30, 0])

        self.assertEqual(result.error_category, ErrorCategory.TIMEOUT)
        self.assertEqual(result.diagnostics.timeout_phase, TimeoutPhase.WORK)
        self.assertEqual([url for url, _ in request_cls.calls], [TARGET])

    def test_no_headers_sent_when_none_requested(self) -> None:
        request_cls = routed_request_cls({TARGET: _page(TARGET)})

        self._execute(request_cls)

        ((_, kwargs),) = request_cls.calls
        self.assertIsNone(kwargs["headers"])


if __name__ == "__main__":
    unittest.main()
