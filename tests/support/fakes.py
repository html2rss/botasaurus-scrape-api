"""Shared test fakes for scrape API layers."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.cookiejar import CookieJar
from typing import Any, ClassVar, cast

from app.engine.driver_protocol import CdpTabProtocol, DriverProtocol


class FakeMetadataResponse:
    status_code = 200
    headers: ClassVar[dict[str, str]] = {"content-type": "text/html"}
    url = "https://example.com/"


class FakeRequests:
    def get(self, _url: str) -> FakeMetadataResponse:
        return FakeMetadataResponse()


class FakeDriverTab:
    def block_urls(self, urls: list[str]) -> None:
        del urls

    def send(self, cdp_obj: Any) -> Any:
        del cdp_obj

    def after_response_received(self, handler: Any, /) -> None:
        del handler

    def add_handler(self, event_type: type[Any], handler: Any, /) -> None:
        del event_type, handler


class FakeDriver:
    page_html: str | None
    current_url: str | None
    requests: list[object]

    def __init__(self, *args: object, **kwargs: Any) -> None:
        del args, kwargs
        self.page_html = "<html><body><h1>Example Domain</h1></body></html>"
        self.current_url = "https://example.com/"
        self.requests = [FakeRequests()]
        self._tab = FakeDriverTab()

    def get(self, *_args: object, **_kwargs: Any) -> None:
        return None

    def google_get(self, *_args: object, **_kwargs: Any) -> None:
        return None

    def wait_for_element(self, *_args: object, **_kwargs: Any) -> None:
        raise RuntimeError("missing selector")

    def scroll_to_bottom(self) -> None:
        return None

    def sleep(self, *_args: object, **_kwargs: Any) -> None:
        return None

    def short_random_sleep(self) -> None:
        return None

    def add_cookies(self, _cookies: list[dict[str, str]]) -> None:
        return None

    def get_cookies(self) -> list[dict[str, Any]]:
        return []

    def detect_and_bypass_cloudflare(self) -> None:
        return None

    def is_bot_detected(self) -> bool:
        return False

    def close(self) -> None:
        return None


def _empty_cookie_batches() -> list[list[dict[str, str]]]:
    return []


def _empty_header_batches() -> list[dict[str, str]]:
    return []


def _empty_navigation() -> list[str]:
    return []


@dataclass(slots=True)
class DriverConfigureState:
    cookies: list[list[dict[str, str]]] = field(default_factory=_empty_cookie_batches)
    headers: list[dict[str, str]] = field(default_factory=_empty_header_batches)
    navigation: list[str] = field(default_factory=_empty_navigation)


class InstrumentedDriverTab(FakeDriverTab):
    def __init__(self, state: DriverConfigureState) -> None:
        self.state = state

    def send(self, cdp_obj: Any) -> Any:
        command = next(cdp_obj)
        if command["method"] == "Network.setExtraHTTPHeaders":
            self.state.headers.append(dict(command["params"]["headers"]))


class TrackingDriver(FakeDriver):
    instances: ClassVar[list[TrackingDriver]] = []
    closed_count: ClassVar[int] = 0

    def __init__(self, *args: object, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.state = DriverConfigureState()
        self._tab = InstrumentedDriverTab(self.state)
        self.closed = False
        self.build_thread = threading.current_thread()
        type(self).instances.append(self)

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.closed_count = 0

    def close(self) -> None:
        self.closed = True
        type(self).closed_count += 1

    def get(self, *_args: object, **_kwargs: Any) -> None:
        if _args and isinstance(_args[0], str):
            self.state.navigation.append(f"get:{_args[0]}")
        return None

    def google_get(self, *_args: object, **_kwargs: Any) -> None:
        if _args and isinstance(_args[0], str):
            self.state.navigation.append(f"google_get:{_args[0]}")
        return None


class InstrumentedDriver(TrackingDriver):
    def add_cookies(self, cookies: list[dict[str, str]]) -> None:
        self.state.cookies.append(list(cookies))


class HealthCheckStub:
    """Callable warm-pool health check returning a tab, None, or raising."""

    def __init__(
        self,
        *,
        healthy: bool = True,
        tab: FakeDriverTab | None = None,
        raises: BaseException | None = None,
    ) -> None:
        self._healthy = healthy
        self._tab = tab or FakeDriverTab()
        self._raises = raises

    def __call__(self, _driver: DriverProtocol) -> CdpTabProtocol | None:
        if self._raises is not None:
            raise self._raises
        if not self._healthy:
            return None
        return cast(CdpTabProtocol, self._tab)


class CaptureDriver(FakeDriver):
    last_init_kwargs: ClassVar[dict[str, Any] | None] = None

    def __init__(self, *args: object, **kwargs: Any) -> None:
        type(self).last_init_kwargs = dict(kwargs)
        super().__init__(*args, **kwargs)


class FakeHttpResponse:
    def __init__(
        self,
        *,
        text: str,
        status_code: int,
        headers: dict[str, str],
        url: str,
    ) -> None:
        self.text = text
        self.status_code = status_code
        self.headers = headers
        self.url = url
        self.cookies = CookieJar()


class FakeRequest:
    response: FakeHttpResponse | None = None

    def get(self, *_args: object, **_kwargs: Any) -> FakeHttpResponse | None:
        return type(self).response

    def close(self) -> None:
        return None


def fake_request_cls(
    *,
    html: str = "<html>ok</html>",
    url: str = "https://example.com/",
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> type[FakeRequest]:
    """Build a patchable botasaurus Request substitute returning one canned response."""
    response = FakeHttpResponse(
        text=html,
        status_code=status_code,
        headers=headers if headers is not None else {"content-type": "text/html"},
        url=url,
    )
    return type("CannedFakeRequest", (FakeRequest,), {"response": response})


class ArticleDriver(FakeDriver):
    ARTICLE_HTML = (
        "<html><body><article><h1>Headline</h1>"
        "<p>Lead paragraph</p></article></body></html>"
    )

    def __init__(self, *args: object, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.page_html = self.ARTICLE_HTML


class FakeRequestId(str):
    def to_json(self) -> str:
        return str(self)


class FakeNetworkResponse:
    def __init__(
        self,
        url: str,
        status: int,
        mime_type: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.url = url
        self.status = status
        self.mime_type = mime_type
        self.headers = headers or {}


class FakeTab:
    """Minimal CDP tab stub for XhrCollector unit tests."""

    MAIN_FRAME_ID = "MAIN"

    def __init__(self, bodies: dict[str, tuple[str, bool]] | None = None) -> None:
        self.bodies = bodies or {}
        self.network_enabled = False
        self.response_handler: Callable[..., None] | None = None
        self.finished_handler: Callable[..., None] | None = None
        self.request_handler: Callable[..., None] | None = None

    def send(self, cdp_obj: Any) -> Any:
        cmd = next(cdp_obj)
        method = cmd.get("method")
        if method == "Network.enable":
            self.network_enabled = True
            try:
                cdp_obj.send({})
            except StopIteration as exc:
                return exc.value
            return None
        if method == "Network.getResponseBody":
            rid = str(cmd["params"]["requestId"])
            body, b64 = self.bodies.get(rid, ("", False))
            try:
                cdp_obj.send({"body": body, "base64Encoded": b64})
            except StopIteration as exc:
                return exc.value
            return None
        if method == "Page.getFrameTree":
            try:
                cdp_obj.send({"frameTree": {"frame": {"id": self.MAIN_FRAME_ID}}})
            except StopIteration as exc:
                return exc.value
            return None
        raise AssertionError(f"unexpected CDP method: {method}")

    def after_response_received(self, handler: Callable[..., None]) -> None:
        self.response_handler = handler

    def add_handler(
        self, event_type: type[object], handler: Callable[..., None]
    ) -> None:
        if event_type.__name__ == "RequestWillBeSent":
            self.request_handler = handler
        else:
            self.finished_handler = handler
