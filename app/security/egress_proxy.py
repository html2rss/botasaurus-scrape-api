"""Pinned-DNS egress proxy: the SSRF policy applied to every outbound connection.

Chromium (``--proxy-server``) and the request tier send all traffic through a
per-driver/per-call loopback listener. The listener resolves each destination
once via ``UrlGuard.resolve_host``, refuses blocked addresses, and connects to
the exact IP it checked, so DNS rebinding cannot swap the address afterwards.
"""

import asyncio
import base64
import logging
import threading
import time
import weakref
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Self
from urllib.parse import unquote, urlsplit

from app.logging_config import get_logger, log_event
from app.security.url_guard import PinnedHost, UrlGuard, ValidationResult

logger = get_logger()

type Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]
type Connector = Callable[[str, int], Awaitable[Streams]]
type HostResolver = Callable[[str, int], PinnedHost | ValidationResult]

CHROME_ERROR_PREFIX = "chrome-error://"
_HEAD_LIMIT = 64 * 1024
_PUMP_CHUNK = 64 * 1024
_HOP_HEADERS = frozenset(
    {"connection", "keep-alive", "proxy-connection", "proxy-authorization"}
)
_FORBIDDEN = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_BAD_GATEWAY = (
    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
)
_ESTABLISHED = b"HTTP/1.1 200 Connection Established\r\n\r\n"

_loop_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_driver_listeners: weakref.WeakKeyDictionary[object, EgressListener] = (
    weakref.WeakKeyDictionary()
)


class EgressBlockedError(Exception):
    """Destination refused by the SSRF policy."""


_monotonic = time.monotonic


class _EgressLoop(asyncio.SelectorEventLoop):
    # Bound at import so patched ``time.monotonic`` (tests) cannot stall it.
    def time(self) -> float:
        return _monotonic()


def _shared_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _loop_lock:
        if _loop is None:
            loop = _EgressLoop()
            threading.Thread(
                target=loop.run_forever, name="egress-proxy", daemon=True
            ).start()
            _loop = loop
        return _loop


async def _open_tcp(host: str, port: int) -> Streams:
    return await asyncio.open_connection(host, port, limit=_HEAD_LIMIT)


async def _pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while chunk := await src.read(_PUMP_CHUNK):
            dst.write(chunk)
            await dst.drain()
        # Half-close: the peer may still be answering the other direction.
        if dst.can_write_eof():
            dst.write_eof()
    except OSError:
        dst.close()


def _split_authority(authority: str, default_port: int) -> tuple[str, int]:
    parsed = urlsplit(f"//{authority}")
    if not parsed.hostname:
        raise ValueError(f"invalid authority: {authority!r}")
    return parsed.hostname, parsed.port or default_port


class EgressListener:
    """One loopback proxy listener; ``upstream`` is the user's optional next hop."""

    def __init__(
        self,
        upstream: str | None = None,
        *,
        resolve: HostResolver = UrlGuard.resolve_host,
        connect: Connector = _open_tcp,
    ) -> None:
        self._resolve = resolve
        self._connect = connect
        self._upstream_host: str | None = None
        self._upstream_port = 0
        self._upstream_auth: str | None = None
        if upstream:
            parsed = urlsplit(upstream)
            if parsed.scheme != "http" or not parsed.hostname:
                raise ValueError("Only http:// upstream proxies are supported")
            self._upstream_host = parsed.hostname
            self._upstream_port = parsed.port or 80
            if parsed.username is not None:
                raw = f"{unquote(parsed.username)}:{unquote(parsed.password or '')}"
                self._upstream_auth = base64.b64encode(raw.encode()).decode("ascii")
        self._blocked: dict[str, str] = {}
        self._blocked_lock = threading.Lock()
        self._loop = _shared_loop()
        self._server = asyncio.run_coroutine_threadsafe(
            asyncio.start_server(self._handle, "127.0.0.1", 0, limit=_HEAD_LIMIT),
            self._loop,
        ).result(timeout=5)
        self.port: int = self._server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def chrome_arguments(self) -> list[str]:
        # Chromium bypasses proxies for loopback unless told otherwise; QUIC
        # and non-proxied WebRTC UDP would also skip the guard.
        return [
            f"--proxy-server={self.url}",
            "--proxy-bypass-list=<-loopback>",
            "--disable-quic",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ]

    @property
    def blocked(self) -> dict[str, str]:
        """Blocked destination host → policy reason, in block order."""
        with self._blocked_lock:
            return dict(self._blocked)

    def clear_blocked(self) -> None:
        """Start a new navigation attempt with an empty ledger."""
        with self._blocked_lock:
            self._blocked.clear()

    def main_frame_block(self, current_url: str) -> str | None:
        """Reason when the page's own navigation was refused by the policy.

        A refused CONNECT leaves Chromium on its error page; a refused plain
        HTTP request leaves the blocked URL in the address bar.
        """
        blocked = self.blocked
        if not blocked:
            return None
        if current_url.startswith(CHROME_ERROR_PREFIX):
            return next(reversed(blocked.values()))
        host = (urlsplit(current_url).hostname or "").rstrip(".")
        return blocked.get(host)

    def close(self) -> None:
        def _shutdown() -> None:
            self._server.close()
            self._server.close_clients()

        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(_shutdown)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _decide(self, host: str, port: int) -> PinnedHost:
        decision = self._resolve(host, port)
        if isinstance(decision, PinnedHost):
            return decision
        if decision.status_code != 403:
            raise OSError(decision.error_message or "Hostname could not be resolved")
        reason = decision.error_message or "Target is blocked"
        with self._blocked_lock:
            self._blocked[host.lower().rstrip(".")] = reason
        log_event(
            logger,
            logging.WARNING,
            "egress_blocked",
            dest_host=host,
            dest_port=port,
            reason=reason,
        )
        raise EgressBlockedError(reason)

    async def _pinned_connect(self, host: str, port: int) -> Streams:
        loop = asyncio.get_running_loop()
        pinned = await loop.run_in_executor(None, self._decide, host, port)
        last_error: OSError | None = None
        for address in pinned.addresses:
            try:
                return await self._connect(str(address), port)
            except OSError as exc:
                last_error = exc
        raise last_error or OSError(f"no address for {host}")

    async def _open_destination(self, host: str, port: int) -> Streams:
        if self._upstream_host is None:
            return await self._pinned_connect(host, port)
        # The destination is still policy-checked although the upstream
        # resolves it; the upstream hop itself is pinned like any destination.
        await asyncio.get_running_loop().run_in_executor(None, self._decide, host, port)
        return await self._pinned_connect(self._upstream_host, self._upstream_port)

    def _proxy_auth_line(self) -> str:
        if self._upstream_auth is None:
            return ""
        return f"Proxy-Authorization: Basic {self._upstream_auth}\r\n"

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            request_line, *header_lines = head.decode("latin-1").split("\r\n")
            method, target, version = request_line.split(" ", 2)
            if method.upper() == "CONNECT":
                host, port = _split_authority(target, 443)
                up_reader, up_writer = await self._open_destination(host, port)
                if self._upstream_host is not None:
                    up_writer.write(
                        (
                            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
                            f"{self._proxy_auth_line()}\r\n"
                        ).encode("latin-1")
                    )
                    reply = await up_reader.readuntil(b"\r\n\r\n")
                    if reply.split(b" ", 2)[1:2] != [b"200"]:
                        up_writer.close()
                        writer.write(_BAD_GATEWAY)
                        return
                writer.write(_ESTABLISHED)
            else:
                parsed = urlsplit(target)
                if parsed.scheme != "http" or not parsed.hostname:
                    raise ValueError(f"unsupported proxy target: {target!r}")
                up_reader, up_writer = await self._open_destination(
                    parsed.hostname, parsed.port or 80
                )
                if self._upstream_host is None:
                    origin = parsed.path or "/"
                    if parsed.query:
                        origin = f"{origin}?{parsed.query}"
                    line = f"{method} {origin} {version}\r\n"
                else:
                    line = f"{method} {target} {version}\r\n{self._proxy_auth_line()}"
                kept = [
                    h
                    for h in header_lines
                    if h and h.split(":", 1)[0].strip().lower() not in _HOP_HEADERS
                ]
                up_writer.write(
                    (
                        line
                        + "".join(f"{h}\r\n" for h in kept)
                        + "Connection: close\r\n\r\n"
                    ).encode("latin-1")
                )
            await writer.drain()
            try:
                await asyncio.gather(_pump(reader, up_writer), _pump(up_reader, writer))
            finally:
                up_writer.close()
        except EgressBlockedError:
            writer.write(_FORBIDDEN)
        except (
            OSError,
            ValueError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            writer.write(_BAD_GATEWAY)
        finally:
            writer.close()


def bind_driver(driver: object, listener: EgressListener) -> None:
    """Tie ``listener`` to ``driver``; it closes with the driver (or its GC)."""
    _driver_listeners[driver] = listener
    weakref.finalize(driver, listener.close)


def driver_listener(driver: object) -> EgressListener | None:
    return _driver_listeners.get(driver)


def release_driver(driver: object) -> None:
    listener = _driver_listeners.pop(driver, None)
    if listener is not None:
        listener.close()
