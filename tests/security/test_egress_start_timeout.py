import asyncio
import unittest
from typing import Any
from unittest.mock import patch

from app.security import egress_proxy


class ListenerStartTimeoutTests(unittest.TestCase):
    def test_a_start_that_outlives_the_wait_never_binds(self) -> None:
        started: list[Any] = []
        real = asyncio.start_server

        async def slow_start(*args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(0.5)
            server = await real(*args, **kwargs)
            started.append(server)
            return server

        with (
            patch.object(egress_proxy, "_START_TIMEOUT_SECONDS", 0.05),
            patch.object(egress_proxy.asyncio, "start_server", slow_start),
            self.assertRaises(TimeoutError),
        ):
            egress_proxy.EgressListener()
        import time

        time.sleep(0.7)
        self.assertEqual(started, [])
