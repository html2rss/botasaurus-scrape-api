"""resolve_cdp_tab never hands back a bare Connection in place of a Tab."""

import unittest
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast

from app.engine.driver_protocol import DriverProtocol, resolve_cdp_tab

Tab = import_module("botasaurus_driver.core.tab").Tab
Connection = import_module("botasaurus_driver.core.connection").Connection


def _page_tab() -> Any:
    tab = object.__new__(Tab)
    tab._target = SimpleNamespace(type_="page")  # pyright: ignore[reportAttributeAccessIssue]
    return tab


def _bare_connection() -> Any:
    conn = object.__new__(Connection)
    conn._target = SimpleNamespace(type_="page")  # pyright: ignore[reportAttributeAccessIssue]
    return conn


class _Driver:
    def __init__(self, targets: list[Any]) -> None:
        self._browser = SimpleNamespace(targets=targets)

    @property
    def _tab(self) -> Any:
        return next(t for t in self._browser.targets if t._target.type_ == "page")


class ResolveCdpTabTests(unittest.TestCase):
    def test_skips_bare_connection_and_returns_real_tab(self) -> None:
        tab = _page_tab()
        driver = _Driver([_bare_connection(), tab])
        self.assertIs(resolve_cdp_tab(cast(DriverProtocol, driver)), tab)

    def test_only_bare_connection_is_no_tab(self) -> None:
        driver = _Driver([_bare_connection()])
        self.assertIsNone(resolve_cdp_tab(cast(DriverProtocol, driver)))

    def test_empty_browser_is_no_tab(self) -> None:
        self.assertIsNone(resolve_cdp_tab(cast(DriverProtocol, _Driver([]))))


if __name__ == "__main__":
    unittest.main()
