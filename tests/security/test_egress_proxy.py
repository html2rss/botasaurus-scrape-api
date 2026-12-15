"""Egress listener: SSRF policy on every hop with pinned DNS."""

import asyncio
import base64
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator, Sequence
from functools import partial
from pathlib import Path
from unittest.mock import patch

from app.logging_config import get_logger, request_log_context
from app.security import egress_proxy
from app.security.egress_proxy import (
    Connector,
    EgressListener,
    HostResolver,
    Streams,
)
from app.security.url_guard import PinnedHost, UrlGuard, ValidationResult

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


class _RefusingConnect:
    async def __call__(self, host: str, port: int) -> Streams:
        raise ConnectionRefusedError(f"{host}:{port}")


class _RecordingConnect:
    def __init__(self, origin_port: int) -> None:
        self.calls: list[tuple[str, int]] = []
        self._origin_port = origin_port

    async def __call__(self, host: str, port: int) -> Streams:
        self.calls.append((host, port))
        return await asyncio.open_connection("127.0.0.1", self._origin_port)


def _remote_exchange(listener: EgressListener, raw: bytes, host: str) -> bytes:
    with socket.create_connection((host, listener.port), timeout=5) as sock:
        sock.sendall(raw)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while chunk := sock.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


def _basic(url: str) -> bytes:
    token = url.split("://", 1)[1].split("@", 1)[0].encode()
    return b"Proxy-Authorization: Basic " + base64.b64encode(token) + b"\r\n"


def _credential(listener: EgressListener) -> str:
    """The ``user:secret`` pair from the advertised URL."""
    return listener.proxy_url_for_remote().split("://", 1)[1].split("@", 1)[0]


def _auth_line(pair: str, name: str = "Proxy-Authorization", scheme: str = "Basic"):
    token = base64.b64encode(pair.encode()).decode()
    return f"{name}: {scheme} {token}\r\n".encode()


def _public_resolver(host: str, port: int | None) -> Sequence[str]:
    del host, port
    return [PUBLIC_IP]


class _CountingResolve:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, host: str, port: int) -> PinnedHost | ValidationResult:
        self.calls += 1
        return UrlGuard.resolve_host(host, port, resolver=_public_resolver)


class RemoteListenerTests(unittest.TestCase):
    HOST = "127.0.0.1"  # connect target; the bind is the wildcard

    def _listener(
        self,
        *,
        resolve: HostResolver = UrlGuard.resolve_host,
        connect: Connector | None = None,
        upstream: str | None = None,
        unauthenticated_limit: int = egress_proxy.UNAUTHENTICATED_LIMIT,
    ) -> EgressListener:
        bind, advertise = "0.0.0.0", "egress.internal"
        if connect is None:
            return EgressListener(
                upstream,
                bind_host=bind,
                advertise_host=advertise,
                unauthenticated_limit=unauthenticated_limit,
                resolve=resolve,
            )
        return EgressListener(
            upstream,
            bind_host=bind,
            advertise_host=advertise,
            unauthenticated_limit=unauthenticated_limit,
            resolve=resolve,
            connect=connect,
        )

    def test_default_stays_loopback_without_auth_even_with_env(self) -> None:
        with (
            patch.dict(os.environ, {"EGRESS_BIND_HOST": "0.0.0.0"}),
            EgressListener() as listener,
        ):
            self.assertEqual(listener.url, f"http://127.0.0.1:{listener.port}")
            self.assertEqual(
                listener.proxy_url_for_remote(), f"http://127.0.0.1:{listener.port}"
            )
            reply = _exchange(listener, b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.1 403"))

    def test_settings_default_bind_host(self) -> None:
        from app.config import Settings

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EGRESS_BIND_HOST", None)
            os.environ.pop("EGRESS_ADVERTISE_HOST", None)
            settings = Settings(_env_file=None)  # type: ignore[call-arg]
        self.assertEqual(settings.egress_bind_host, "127.0.0.1")
        self.assertIsNone(settings.egress_advertise_host)

    def test_off_loopback_bind_and_advertised_url(self) -> None:
        with self._listener() as listener:
            url = listener.proxy_url_for_remote()
            self.assertRegex(
                url, rf"^http://egress:[\w-]+@egress\.internal:{listener.port}$"
            )
            with self.assertRaises(RuntimeError):
                _ = listener.chrome_arguments
            with self.assertRaises(RuntimeError):
                _ = listener.url

    def test_advertise_host_is_stripped(self) -> None:
        with EgressListener(
            bind_host=" 0.0.0.0 ",
            advertise_host=" egress.internal ",
        ) as listener:
            self.assertIn("@egress.internal:", listener.proxy_url_for_remote())

    def test_wildcard_bind_needs_advertise_host(self) -> None:
        for host in ("0.0.0.0", "::", "::0", "0:0:0:0:0:0:0:0", " 0.0.0.0 ", ""):
            with self.subTest(host=host), self.assertRaises(ValueError):
                EgressListener(bind_host=host)

    def test_localhost_literal_is_loopback_and_unparsable_is_not(self) -> None:
        self.assertTrue(egress_proxy.is_loopback_host("localhost"))
        self.assertTrue(egress_proxy.is_loopback_host("::1"))
        self.assertFalse(egress_proxy.is_loopback_host("egress-api"))
        self.assertFalse(egress_proxy.is_loopback_host("10.0.0.5"))

    def test_missing_or_wrong_credential_gets_407_without_dialing(self) -> None:
        connect = _RecordingConnect(origin_port=9)
        resolve = partial(UrlGuard.resolve_host, resolver=_resolver([PUBLIC_IP]))
        with self._listener(resolve=resolve, connect=connect) as listener:
            for head in (
                b"",
                b"Proxy-Authorization: Basic "
                + base64.b64encode(b"egress:nope")
                + b"\r\n",
                b"Proxy-Authorization: Bearer abc\r\n",
            ):
                for line in (
                    b"CONNECT pub.example:443 HTTP/1.1\r\n",
                    b"GET http://pub.example/ HTTP/1.1\r\n",
                ):
                    with self.subTest(head=head, line=line):
                        reply = _remote_exchange(
                            listener, line + head + b"\r\n", self.HOST
                        )
                        self.assertTrue(reply.startswith(b"HTTP/1.1 407"))
                        self.assertIn(b"Proxy-Authenticate: Basic", reply)
        self.assertEqual(connect.calls, [])
        self.assertEqual(listener.blocked, {})

    def test_correct_credential_passes(self) -> None:
        origin = _Origin(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        connect = _RecordingConnect(origin.port)
        resolve = partial(UrlGuard.resolve_host, resolver=_resolver([PUBLIC_IP]))
        with self._listener(resolve=resolve, connect=connect) as listener:
            auth = _basic(listener.proxy_url_for_remote())
            reply = _remote_exchange(
                listener,
                b"GET http://pub.example/ HTTP/1.1\r\n" + auth + b"\r\n",
                self.HOST,
            )
        self.assertTrue(reply.endswith(b"ok"))
        self.assertEqual(connect.calls, [(PUBLIC_IP, 80)])
        self.assertNotIn(b"Proxy-Authorization", origin.received)

    def test_credentials_are_isolated_between_listeners(self) -> None:
        connect = _RecordingConnect(origin_port=9)
        with self._listener(connect=connect) as a, self._listener(connect=connect) as b:
            self.assertNotEqual(
                a.proxy_url_for_remote().split("@")[0],
                b.proxy_url_for_remote().split("@")[0],
            )
            reply = _remote_exchange(
                b,
                b"CONNECT pub.example:443 HTTP/1.1\r\n"
                + _basic(a.proxy_url_for_remote())
                + b"\r\n",
                self.HOST,
            )
        self.assertTrue(reply.startswith(b"HTTP/1.1 407"))
        self.assertEqual(connect.calls, [])

    def test_ssrf_guard_still_blocks_private_targets_with_credential(self) -> None:
        connect = _RecordingConnect(origin_port=9)
        with self._listener(connect=connect) as listener:
            auth = _basic(listener.proxy_url_for_remote())
            for target in (
                "10.0.0.1:443",
                f"127.0.0.1:{listener.port}",
                "169.254.169.254:80",
            ):
                with self.subTest(target=target):
                    reply = _remote_exchange(
                        listener,
                        f"CONNECT {target} HTTP/1.1\r\n".encode() + auth + b"\r\n",
                        self.HOST,
                    )
                    self.assertTrue(reply.startswith(b"HTTP/1.1 403"))
        self.assertEqual(connect.calls, [])

    def test_no_resolve_on_407_and_malformed_line_is_407(self) -> None:
        resolve = _CountingResolve()
        connect = _RecordingConnect(origin_port=9)
        with self._listener(resolve=resolve, connect=connect) as listener:
            for raw in (
                b"CONNECT pub.example:443 HTTP/1.1\r\n\r\n",
                b"garbage\r\n\r\n",
                b"GET ftp://x HTTP/1.1\r\n\r\n",
            ):
                with self.subTest(raw=raw):
                    reply = _remote_exchange(listener, raw, self.HOST)
                    self.assertTrue(reply.startswith(b"HTTP/1.1 407"))
        self.assertEqual(resolve.calls, 0)
        self.assertEqual(connect.calls, [])

    def test_header_variants(self) -> None:
        with self._listener() as listener:
            good = _credential(listener)
            user, _, secret = good.partition(":")
            bad = _auth_line("egress:nope")
            cases = [
                ("lowercase scheme", _auth_line(good, scheme="basic"), True),
                (
                    "lowercase name",
                    _auth_line(good, name="proxy-authorization"),
                    True,
                ),
                ("bad then good", bad + _auth_line(good), True),
                ("good then bad", _auth_line(good) + bad, True),
                ("bad only", bad + bad, False),
                ("wrong user", _auth_line(f"admin:{secret}"), False),
                (
                    "malformed base64",
                    b"Proxy-Authorization: Basic !!not-base64!!\r\n",
                    False,
                ),
                ("empty value", b"Proxy-Authorization:\r\n", False),
            ]
            for label, headers, ok in cases:
                with self.subTest(label):
                    reply = _remote_exchange(
                        listener,
                        b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n" + headers + b"\r\n",
                        self.HOST,
                    )
                    # An authorized request reaches the guard (403 for 10/8).
                    self.assertTrue(
                        reply.startswith(b"HTTP/1.1 403" if ok else b"HTTP/1.1 407")
                    )
            self.assertEqual(user, "egress")

    def test_credential_not_forwarded_to_upstream_proxy(self) -> None:
        origin = _Origin(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        connect = _RecordingConnect(origin.port)
        with self._listener(
            resolve=_CountingResolve(),
            connect=connect,
            upstream="http://up:pw@up.example:3128",
        ) as listener:
            pair = _credential(listener)
            reply = _remote_exchange(
                listener,
                b"GET http://pub.example/ HTTP/1.1\r\n" + _auth_line(pair) + b"\r\n",
                self.HOST,
            )
        self.assertTrue(reply.endswith(b"ok"))
        self.assertIn(
            b"Proxy-Authorization: Basic " + base64.b64encode(b"up:pw"), origin.received
        )
        self.assertNotIn(pair.split(":", 1)[1].encode(), origin.received)
        self.assertNotIn(base64.b64encode(pair.encode()), origin.received)

    def test_pipelined_request_only_reaches_the_guarded_destination(self) -> None:
        origin = _Origin(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        connect = _RecordingConnect(origin.port)
        with self._listener(resolve=_CountingResolve(), connect=connect) as listener:
            auth = _auth_line(_credential(listener))
            _remote_exchange(
                listener,
                b"GET http://pub.example/ HTTP/1.1\r\n"
                + auth
                + b"\r\n"
                + b"GET http://10.0.0.1/secret HTTP/1.1\r\n"
                + b"\r\n",
                self.HOST,
            )
        self.assertEqual(connect.calls, [(PUBLIC_IP, 80)])

    def test_unauthenticated_connection_cap(self) -> None:
        with self._listener(unauthenticated_limit=1) as listener:
            idle = socket.create_connection((self.HOST, listener.port), timeout=5)
            try:
                time.sleep(0.2)
                with socket.create_connection(
                    (self.HOST, listener.port), timeout=5
                ) as extra:
                    self.assertEqual(extra.recv(1024), b"")
            finally:
                idle.close()
            reply = b""
            for _ in range(40):
                reply = _remote_exchange(
                    listener, b"CONNECT pub.example:443 HTTP/1.1\r\n\r\n", self.HOST
                )
                if reply.startswith(b"HTTP/1.1 407"):
                    break
                time.sleep(0.05)
            self.assertTrue(reply.startswith(b"HTTP/1.1 407"))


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

    def test_upstream_gets_checked_hostname_and_auth(self) -> None:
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
        # The destination was checked locally; the upstream still gets the name.
        self.assertTrue(upstream.received.startswith(b"CONNECT example.com:443 "))

    def test_upstream_plain_http_keeps_hostname_authority(self) -> None:
        upstream = _Origin(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        connect = _RecordingConnect(upstream.port)
        resolve = partial(
            UrlGuard.resolve_host, resolver=_resolver([PUBLIC_IP], ["8.8.4.4"])
        )
        with EgressListener(
            "http://proxy.example:8080", resolve=resolve, connect=connect
        ) as listener:
            reply = _exchange(
                listener,
                b"GET http://pinned.example/feed HTTP/1.1\r\nHost: pinned.example\r\n\r\n",
            )
        self.assertTrue(reply.endswith(b"ok"))
        self.assertTrue(
            upstream.received.startswith(b"GET http://pinned.example:80/feed ")
        )
        self.assertIn(b"Host: pinned.example\r\n", upstream.received)

    def test_upstream_mode_still_refuses_private_destination(self) -> None:
        connect = _RecordingConnect(origin_port=9)
        with EgressListener("http://proxy.example:8080", connect=connect) as listener:
            reply = _exchange(listener, b"CONNECT 169.254.169.254:80 HTTP/1.1\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.1 403"))
        self.assertEqual(connect.calls, [])

    def test_main_frame_block_only_matches_navigation_hosts(self) -> None:
        with EgressListener() as listener:
            _exchange(listener, b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n\r\n")
            self.assertIsNone(listener.main_frame_block(["example.com"]))
            _exchange(listener, b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n")
        reason = listener.main_frame_block(["example.com", "127.0.0.1"])
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("127.0.0.1", reason)

    def test_blocked_ledger_dedupes_hosts_and_never_evicts(self) -> None:
        with (
            patch.object(egress_proxy, "BLOCKED_LEDGER_LIMIT", 4),
            EgressListener() as listener,
        ):
            _exchange(listener, b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n")
            for _ in range(10):
                _exchange(listener, b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n\r\n")
            for octet in range(2, 9):
                raw = f"CONNECT 10.0.0.{octet}:443 HTTP/1.1\r\n\r\n".encode()
                self.assertTrue(_exchange(listener, raw).startswith(b"HTTP/1.1 403"))
        blocked = listener.blocked
        self.assertEqual(
            list(blocked), ["127.0.0.1", "10.0.0.1", "10.0.0.2", "10.0.0.3"]
        )

    def test_resolution_runs_on_bounded_dns_executor(self) -> None:
        seen: list[str] = []

        def resolver(_h: str, _p: int | None) -> list[str]:
            seen.append(threading.current_thread().name)
            return ["10.0.0.9"]

        with EgressListener(
            resolve=partial(UrlGuard.resolve_host, resolver=resolver)
        ) as listener:
            _exchange(listener, b"CONNECT slow.example:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(seen and seen[0].startswith("egress-dns"))

    def test_slow_resolution_times_out_as_bad_gateway(self) -> None:
        def resolver(_h: str, _p: int | None) -> list[str]:
            time.sleep(0.5)
            return [PUBLIC_IP]

        with (
            patch.object(egress_proxy, "RESOLVE_TIMEOUT_SECONDS", 0.1),
            EgressListener(
                resolve=partial(UrlGuard.resolve_host, resolver=resolver)
            ) as listener,
        ):
            reply = _exchange(listener, b"CONNECT slow.example:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.1 502"))

    def test_pinned_answer_is_reused_across_connections(self) -> None:
        lookups: list[str] = []

        def resolver(host: str, _p: int | None) -> list[str]:
            lookups.append(host)
            return [PUBLIC_IP]

        with EgressListener(
            resolve=partial(UrlGuard.resolve_host, resolver=resolver),
            connect=_RefusingConnect(),
        ) as listener:
            for _ in range(3):
                _exchange(listener, b"CONNECT pub.example:443 HTTP/1.1\r\n\r\n")
        self.assertEqual(lookups, ["pub.example"])

    def test_hung_lookups_hold_only_their_own_listener_slots(self) -> None:
        release = threading.Event()

        def resolver(host: str, _p: int | None) -> list[str]:
            if host == "hang.example":
                release.wait(5)
            return ["10.0.0.9"]

        resolve = partial(UrlGuard.resolve_host, resolver=resolver)
        connect_hang = b"CONNECT hang.example:443 HTTP/1.1\r\n\r\n"
        connect_other = b"CONNECT other.example:443 HTTP/1.1\r\n\r\n"
        with (
            patch.object(egress_proxy, "RESOLVE_TIMEOUT_SECONDS", 0.2),
            patch.object(egress_proxy, "DNS_SLOTS_PER_LISTENER", 1),
            EgressListener(resolve=resolve) as hostile,
            EgressListener(resolve=resolve) as other,
        ):
            try:
                self.assertTrue(
                    _exchange(hostile, connect_hang).startswith(b"HTTP/1.1 502")
                )
                # The timed-out thread still holds the slot ...
                self.assertTrue(
                    _exchange(hostile, connect_other).startswith(b"HTTP/1.1 502")
                )
                # ... but another listener's lookups are unaffected.
                self.assertTrue(
                    _exchange(other, connect_other).startswith(b"HTTP/1.1 403")
                )
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if _exchange(hostile, connect_other).startswith(b"HTTP/1.1 403"):
                    break
                time.sleep(0.05)
            else:
                self.fail("slot was not released after the lookup returned")

    def test_silent_client_is_dropped_after_head_timeout(self) -> None:
        with (
            patch.object(egress_proxy, "HEAD_TIMEOUT_SECONDS", 0.1),
            EgressListener() as listener,
            socket.create_connection(("127.0.0.1", listener.port), timeout=5) as sock,
        ):
            started = time.monotonic()
            reply = sock.recv(65536)
        self.assertTrue(reply.startswith(b"HTTP/1.1 502"))
        self.assertLess(time.monotonic() - started, 3)

    def test_chrome_arguments_force_loopback_through_proxy(self) -> None:
        with EgressListener() as listener:
            args = listener.chrome_arguments
        self.assertIn(f"--proxy-server={listener.url}", args)
        self.assertIn("--proxy-bypass-list=<-loopback>", args)
        self.assertIn("--disable-quic", args)

    def test_blocked_host_is_logged_once_with_request_context(self) -> None:
        with (
            self.assertLogs(get_logger(), "INFO") as logs,
            request_log_context(request_id="req-1", host="page.example"),
            EgressListener() as listener,
        ):
            for _ in range(3):
                _exchange(listener, b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n\r\n")
        events = [
            (getattr(r, "event_name", None), getattr(r, "event_fields", {}))
            for r in logs.records
        ]
        blocked = [f for name, f in events if name == "egress_blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["request_id"], "req-1")
        (summary,) = [f for name, f in events if name == "egress_summary"]
        self.assertEqual(summary["blocked_connections"], 3)
        self.assertEqual(summary["request_id"], "req-1")

    def test_upstream_refusal_is_summarised_as_warning(self) -> None:
        upstream = _Origin(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        resolve = partial(
            UrlGuard.resolve_host, resolver=_resolver([PUBLIC_IP], ["8.8.4.4"])
        )
        with (
            self.assertLogs(get_logger(), "WARNING") as logs,
            EgressListener(
                "http://proxy.example:8080",
                resolve=resolve,
                connect=_RecordingConnect(upstream.port),
            ) as listener,
        ):
            reply = _exchange(listener, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.1 502"))
        (record,) = [
            r
            for r in logs.records
            if getattr(r, "event_name", None) == "egress_summary"
        ]
        fields = getattr(record, "event_fields", {})
        self.assertEqual(fields["upstream_refused"], 1)
        self.assertEqual(fields["upstream_status"], "407")

    def test_quiet_listener_logs_no_summary(self) -> None:
        with self.assertNoLogs(get_logger(), "INFO"):
            EgressListener().close()

    def test_seed_profile_keeps_existing_prefs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_path = Path(tmp) / "Default" / "Preferences"
            prefs_path.parent.mkdir()
            prefs_path.write_text('{"intl": {"accept_languages": "de"}}')
            egress_proxy.seed_profile(Path(tmp))
            prefs = json.loads(prefs_path.read_text())
        self.assertEqual(prefs["intl"], {"accept_languages": "de"})
        self.assertFalse(prefs["webrtc"]["nonproxied_udp_enabled"])


if __name__ == "__main__":
    unittest.main()
