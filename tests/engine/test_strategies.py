"""Unit tests for strategy resolution and driver scrolling helpers."""

import unittest
from typing import cast
from unittest.mock import MagicMock

from app.engine.driver_protocol import DriverProtocol
from app.engine.strategies import apply_scrolling, configure_driver, resolve_strategies
from app.exceptions import BrowserTabUnavailableError
from app.schemas.enums import NavigationMode
from tests.support.factories import scrape_request


class _EmptyTabDriver:
    @property
    def _tab(self) -> object:
        raise StopIteration


class StrategyTests(unittest.TestCase):
    def test_strategy_selection(self) -> None:
        self.assertEqual(
            resolve_strategies(NavigationMode.AUTO, 0),
            [NavigationMode.GOOGLE_GET],
        )
        self.assertEqual(
            resolve_strategies(NavigationMode.AUTO, 2),
            [
                NavigationMode.GOOGLE_GET,
                NavigationMode.GOOGLE_GET_BYPASS,
                NavigationMode.GET,
            ],
        )
        self.assertEqual(
            resolve_strategies(NavigationMode.GET, 2),
            [NavigationMode.GET, NavigationMode.GET, NavigationMode.GET],
        )

    def test_apply_scrolling(self) -> None:
        mock_driver = MagicMock()
        mock_driver.scroll_to_bottom = MagicMock()
        apply_scrolling(mock_driver)
        mock_driver.scroll_to_bottom.assert_called_once()

    def test_configure_driver_sets_cookies_on_root_path_and_survives_rejection(
        self,
    ) -> None:
        mock_driver = MagicMock()
        mock_driver._tab = None
        mock_driver.add_cookies.side_effect = [RuntimeError("bad cookie"), None]
        payload = scrape_request(cookies={"bad": "x", "ok": "y"})
        configure_driver(
            cast(DriverProtocol, mock_driver), payload, "https://e.com/a/b"
        )
        self.assertEqual(
            mock_driver.add_cookies.call_args.args[0],
            [{"name": "ok", "value": "y", "url": "https://e.com/a/b", "path": "/"}],
        )

    def test_configure_driver_overrides_timezone_on_the_tab(self) -> None:
        mock_driver = MagicMock()
        configure_driver(
            cast(DriverProtocol, mock_driver),
            scrape_request(),
            "https://example.com/",
            timezone="Europe/Berlin",
        )
        (command,) = mock_driver._tab.send.call_args.args
        self.assertEqual(
            next(command),
            {
                "method": "Emulation.setTimezoneOverride",
                "params": {"timezoneId": "Europe/Berlin"},
            },
        )

    def test_configure_driver_without_tab_fails_closed_for_headers(self) -> None:
        driver = _EmptyTabDriver()
        with self.assertRaises(BrowserTabUnavailableError):
            configure_driver(
                cast(DriverProtocol, driver),
                scrape_request(headers={"X-Test": "1"}),
                "https://example.com/",
            )

    def test_configure_driver_without_tab_fails_closed_for_trackers(self) -> None:
        driver = _EmptyTabDriver()
        with self.assertRaises(BrowserTabUnavailableError):
            configure_driver(
                cast(DriverProtocol, driver),
                scrape_request(block_trackers=True),
                "https://example.com/",
            )

    def test_configure_driver_without_tab_and_nothing_requested_proceeds(self) -> None:
        configure_driver(
            cast(DriverProtocol, _EmptyTabDriver()),
            scrape_request(block_trackers=False),
            "https://example.com/",
        )


if __name__ == "__main__":
    unittest.main()
