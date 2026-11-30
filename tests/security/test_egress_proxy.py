"""Egress listener: SSRF policy on every hop with pinned DNS."""

import asyncio
import base64
import socket
import threading
import unittest
from collections.abc import Iterator, Sequence
from functools import partial

from app.security.egress_proxy import CHROME_ERROR_PREFIX, EgressListener, Streams
from app.security.url_guard import PinnedHost, UrlGuard

PUBLIC_IP = "93.184.215.14"


def _resolver(*answers: Sequence[str]):
    """Return a resolver yielding each answer in turn (TTL-0 rebinding)."""
    queue: Iterator[Sequence[str]] = iter(answers)

    def resolve(host: str, port: int | None) -> Sequence[str]:
        del host, port
        return next(queue)

    return resolve


def _exchange(listener: EgressListener, raw: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", listener.port), timeout=5) as sock:
        sock.sendall(raw)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while chunk := sock.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


class _Origin:
    """One-shot TCP peer that records the request head and sends ``reply``."""

    def __init__(self, reply: bytes) -> None:
        self.received = b""
        self._reply = reply
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            while b"\r\n\r\n" not in self.received:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                self.received += chunk
            conn.sendall(self._reply)
        self._sock.close()


class _RecordingConnect:
    def __init__(self, origin_port: int) -> None:
        self.calls: list[tuple[str, int]] = []
        self._origin_port = origin_port

    async def __call__(self, host: str, port: int) -> Streams:
        self.calls.append((host, port))
        return await asyncio.open_connection("127.0.0.1", self._origin_port)


class EgressListenerTests(unittest.TestCase):
    def test_rebinding_to_private_ip_is_refused_after_public_precheck(self) -> None:
        resolve = _resolver([PUBLIC_IP], ["169.254.169.254"])
        precheck = UrlGuard.resolve_host("rebind.example", 443, resolver=resolve)
        self.assertIsInstance(precheck, PinnedHost)

        connect = _RecordingConnect(origin_port=9)
        with EgressListener(
            resolve=partial(UrlGuard.resolve_host, resolver=resolve), connect=connect
        ) as listener:
            reply = _exchange(listener, b"CONNECT rebind.example:443 HTTP/1.1\r\n\r\n")

        self.assertTrue(reply.startswith(b"HTTP/1.1 403"))
        self.assertEqual(connect.calls, [])
        self.assertIn("169.254.169.254", listener.blocked["rebind.example"])

    def test_connects_to_the_checked_address_not_the_hostname(self) -> None:
        origin = _Origin(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        connect = _RecordingConnect(origin.port)
        resolve = partial(UrlGuard.resolve_host, resolver=_resolver([PUBLIC_IP]))
        with EgressListener(resolve=resolve, connect=connect) as listener:
            reply = _exchange(
                listener,
                b"GET http://pinned.example/feed?x=1 HTTP/1.1\r\n"
                b"Host: pinned.example\r\nProxy-Connection: keep-alive\r\n\r\n",
            )

        self.assertEqual(connect.calls, [(PUBLIC_IP, 80)])
        self.assertTrue(reply.endswith(b"ok"))
        self.assertTrue(origin.received.startswith(b"GET /feed?x=1 HTTP/1.1\r\n"))
        self.assertIn(b"Connection: close\r\n", origin.received)
        self.assertNotIn(b"Proxy-Connection", origin.received)
        self.assertEqual(listener.blocked, {})

    def test_blocks_private_literals_on_every_hop_kind(self) -> None:
        cases = [
            b"CONNECT 127.0.0.1:4010 HTTP/1.1\r\n\r\n",
            b"CONNECT [::ffff:169.254.169.254]:443 HTTP/1.1\r\n\r\n",
            b"GET http://169.254.169.254/latest/meta-data/ HTTP/1.1\r\n\r\n",
            b"GET http://10.0.0.1/ HTTP/1.1\r\n\r\n",
            b"CONNECT localhost:443 HTTP/1.1\r\n\r\n",
        ]
        with EgressListener() as listener:
            for raw in cases:
                with self.subTest(raw=raw):
                    self.assertTrue(
                        _exchange(listener, raw).startswith(b"HTTP/1.1 403")
                    )
        self.assertEqual(
            set(listener.blocked),
            {
                "127.0.0.1",
                "::ffff:169.254.169.254",
                "169.254.169.254",
                "10.0.0.1",
                "localhost",
            },
        )

    def test_upstream_proxy_is_pinned_and_authenticated(self) -> None:
        upstream = _Origin(b"HTTP/1.1 200 Connection established\r\n\r\n")
        connect = _RecordingConnect(upstream.port)
        resolve = partial(
            UrlGuard.resolve_host, resolver=_resolver([PUBLIC_IP], ["8.8.4.4"])
        )
        with EgressListener(
            "http://user:p%40ss@proxy.example:8080", resolve=resolve, connect=connect
        ) as listener:
            reply = _exchange(listener, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")

        self.assertTrue(reply.startswith(b"HTTP/1.1 200"))
        self.assertEqual(connect.calls, [("8.8.4.4", 8080)])
        token = base64.b64encode(b"user:p@ss").decode()
        self.assertIn(
            f"Proxy-Authorization: Basic {token}\r\n".encode(), upstream.received
        )
        self.assertTrue(upstream.received.startswith(b"CONNECT example.com:443 "))

    def test_upstream_mode_still_refuses_private_destination(self) -> None:
        connect = _RecordingConnect(origin_port=9)
        with EgressListener("http://proxy.example:8080", connect=connect) as listener:
            reply = _exchange(listener, b"CONNECT 169.254.169.254:80 HTTP/1.1\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.1 403"))
        self.assertEqual(connect.calls, [])

    def test_main_frame_block_maps_error_page_and_blocked_host(self) -> None:
        with EgressListener() as listener:
            self.assertIsNone(listener.main_frame_block(f"{CHROME_ERROR_PREFIX}x/"))
            _exchange(listener, b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n")
        self.assertIsNotNone(listener.main_frame_block(f"{CHROME_ERROR_PREFIX}x/"))
        self.assertIsNotNone(listener.main_frame_block("https://127.0.0.1/admin"))
        self.assertIsNone(listener.main_frame_block("https://example.com/"))

    def test_chrome_arguments_force_loopback_through_proxy(self) -> None:
        with EgressListener() as listener:
            args = listener.chrome_arguments
        self.assertIn(f"--proxy-server={listener.url}", args)
        self.assertIn("--proxy-bypass-list=<-loopback>", args)
        self.assertIn("--disable-quic", args)


if __name__ == "__main__":
    unittest.main()
