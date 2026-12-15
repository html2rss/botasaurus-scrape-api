"""Typed seams over the Botasaurus Driver.

Every member is verified against the real ``Driver``/``Tab`` classes in
``tests/engine/test_driver_contract.py``; do not declare methods the vendor lacks.
"""

import logging
import time
from typing import Any, Protocol

from app.engine.budget import TAB_APPEAR_POLL_SECONDS, TAB_APPEAR_WAIT_SECONDS
from app.logging_config import get_logger, log_event
from app.security.egress_proxy import release_driver

logger = get_logger()


class CdpTabProtocol(Protocol):
    # Event handlers run on the CDP listener thread, which also delivers command
    # replies: a send from a handler must pass ``wait_for_response=False``.
    def send(self, cdp_obj: Any, /, *, wait_for_response: bool = ...) -> Any: ...

    def after_response_received(self, handler: Any, /) -> None: ...

    def add_handler(self, event_type: type[Any], handler: Any, /) -> None: ...


class TabProtocol(CdpTabProtocol, Protocol):
    # Instance attributes of the vendor ``Connection``; ``queue`` receives every
    # command reply from the listener thread, ``websocket`` sends raw frames.
    websocket: Any
    queue: Any

    def block_urls(self, urls: list[str]) -> None: ...


class BrowserProtocol(Protocol):
    targets: list[Any]


class DriverRequestResponseProtocol(Protocol):
    status_code: int | None
    headers: dict[str, str] | object | None


class DriverRequestProtocol(Protocol):
    url: str | None
    response: DriverRequestResponseProtocol | None


class DriverProtocol(Protocol):
    page_html: str | None
    current_url: str | None
    requests: object

    def get(self, url: str, /, **kwargs: Any) -> Any: ...

    def google_get(self, url: str, /, **kwargs: Any) -> Any: ...

    def wait_for_element(self, selector: str, /, **kwargs: Any) -> Any: ...

    def sleep(self, seconds: float, /) -> None: ...

    def short_random_sleep(self) -> None: ...

    def scroll_to_bottom(self) -> None: ...

    def add_cookies(self, cookies: list[dict[str, str]]) -> None: ...

    def get_cookies(self) -> list[dict[str, Any]]: ...

    def detect_and_bypass_cloudflare(self) -> None: ...

    def is_bot_detected(self) -> bool: ...

    def close(self) -> None: ...

    @property
    def _tab(self) -> TabProtocol: ...

    # Instance attribute set in ``Driver.__init__`` (checked in test_driver_contract).
    _browser: BrowserProtocol


_STOPITERATION_RUNTIME = "StopIteration interacts badly with generators"


def resolve_cdp_tab(
    driver: DriverProtocol, wait_seconds: float = TAB_APPEAR_WAIT_SECONDS
) -> TabProtocol | None:
    """Return the driver's real page ``Tab``, or ``None`` when there is none yet.

    Botasaurus exposes ``_tab`` as a property that calls ``get_first_tab()``.
    An empty browser raises ``StopIteration``; a generator boundary turns that
    into ``RuntimeError``. Both are treated as no tab.

    ``Browser.update_targets`` can register a page as a bare ``Connection``
    (no CDP event API) before ``TargetCreated`` adds its ``Tab``, and
    ``get_first_tab`` returns the first. Only a ``Tab`` is returned: the real
    one is polled for among ``browser.targets`` for ``wait_seconds``,
    then the result is ``None``.
    """
    from botasaurus_driver.core.connection import Connection
    from botasaurus_driver.core.tab import Tab

    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            tab = driver._tab  # pyright: ignore[reportPrivateUsage]
            if not isinstance(tab, Connection) or isinstance(tab, Tab):
                return tab
            for target in driver._browser.targets:  # pyright: ignore[reportPrivateUsage]
                if isinstance(target, Tab) and target.target.type_ == "page":
                    return target
        except StopIteration as exc:
            logger.debug("driver_tab_unavailable error=%s", exc)
            return None
        except RuntimeError as exc:
            if _STOPITERATION_RUNTIME not in str(exc):
                raise
            logger.debug("driver_tab_unavailable error=%s", exc)
            return None
        if time.monotonic() >= deadline:
            logger.debug("driver_tab_unavailable error=no Tab among page targets")
            return None
        time.sleep(TAB_APPEAR_POLL_SECONDS)


def close_driver(driver: DriverProtocol) -> None:
    """Best-effort ``driver.close()``; failures are logged, never raised."""
    try:
        driver.close()
    except Exception as exc:
        log_event(logger, logging.WARNING, "driver_close_failed", error=str(exc))
    finally:
        release_driver(driver)
