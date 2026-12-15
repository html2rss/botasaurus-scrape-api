"""Protocols must only declare members the real Botasaurus classes have."""

import inspect
import re
import unittest
from importlib import import_module
from typing import get_protocol_members

from app.engine.driver_protocol import DriverProtocol, TabProtocol

BrowserTab = import_module("botasaurus_driver.driver").BrowserTab
Driver = import_module("botasaurus_driver.driver").Driver
Tab = import_module("botasaurus_driver.core.tab").Tab
Connection = import_module("botasaurus_driver.core.connection").Connection


class DriverContractTests(unittest.TestCase):
    def test_driver_protocol_members_exist_on_vendor_driver(self) -> None:
        # Instance attributes are set in ``BrowserTab.__init__``, which ``Driver`` inherits.
        init_source = inspect.getsource(BrowserTab.__init__)
        missing = [
            m
            for m in get_protocol_members(DriverProtocol)
            if not hasattr(Driver, m)
            and re.search(rf"^\s*self\.{m}\s*(:[^=\n]+)?=", init_source, re.M) is None
        ]
        self.assertEqual(missing, [])

    def test_cdp_tab_protocol_members_exist_on_vendor_tab(self) -> None:
        # ``queue`` and ``websocket`` are set per instance, not on the class.
        probe = Connection("ws://probe.invalid")
        missing = [
            m
            for m in get_protocol_members(TabProtocol)
            if not hasattr(Tab, m) and not hasattr(probe, m)
        ]
        self.assertEqual(missing, [])

    def test_listener_reads_queue_per_message_and_ws_sends_thread_safely(self) -> None:
        listener = inspect.getsource(
            import_module("botasaurus_driver.core.connection").Listener
        )
        self.assertIn("self.connection.queue.put(", listener)
        app = inspect.getsource(import_module("websocket._app").WebSocketApp)
        self.assertIn("enable_multithread=True", app)


if __name__ == "__main__":
    unittest.main()
