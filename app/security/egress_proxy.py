"""Pinned-DNS egress proxy: the SSRF policy applied to every outbound connection.

Chromium (``--proxy-server``) and the request tier send all traffic through a
per-driver/per-call loopback listener. The listener resolves each destination
once via ``UrlGuard.resolve_host``, refuses blocked addresses, and connects to
the exact IP it checked, so DNS rebinding cannot swap the address afterwards.
WebRTC, which would send UDP around any HTTP proxy, is limited to proxied
transports through the profile (``seed_profile``).
With an upstream proxy, the destination is still checked first, but the
upstream receives the hostname and resolves it on its own network.
"""

import asyncio
import base64
import hmac
import ipaddress
import json
import logging
import secrets
import threading
import time
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import unquote, urlsplit

from app.logging_config import get_logger, log_event, request_log_fields
from app.security.url_guard import PinnedHost, UrlGuard, ValidationResult

logger = get_logger()

type Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]
type Connector = Callable[[str, int], Awaitable[Streams]]
type HostResolver = Callable[[str, int], PinnedHost | ValidationResult]

# Module-level so tests can shorten them.
RESOLVE_TIMEOUT_SECONDS = 5.0
# Lookups one listener may hold on the DNS pool, counted until the thread
# returns (a timed-out getaddrinfo keeps its thread).
DNS_SLOTS_PER_LISTENER = 4
HEAD_TIMEOUT_SECONDS = 10.0
BLOCKED_LEDGER_LIMIT = 1024
_HEAD_LIMIT = 64 * 1024
_PUMP_CHUNK = 64 * 1024
_HOP_HEADERS = frozenset(
    {"connection", "keep-alive", "proxy-connection", "proxy-authorization"}
)
_FORBIDDEN = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_BAD_GATEWAY = (
    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
)
_PROXY_AUTH_REQUIRED = (
    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
    b'Proxy-Authenticate: Basic realm="egress"\r\n'
    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
)
_REMOTE_USER = "egress"
# Connections one remote-bound listener holds before authenticating.
UNAUTHENTICATED_LIMIT = 16
_ESTABLISHED = b"HTTP/1.1 200 Connection Established\r\n\r\n"

# getaddrinfo is blocking and cannot be cancelled; a dedicated pool keeps slow
# DNS off the loop's default executor. 32 workers hold the slots of 8
# listeners (default 4 scrape workers plus a warm spare fit), so one hostile
# page cannot starve another scrape's lookups.
_dns_executor = ThreadPoolExecutor(max_workers=32, thread_name_prefix="egress-dns")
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


def _authority(address: str, port: int) -> str:
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def _split_authority(authority: str, default_port: int) -> tuple[str, int]:
    parsed = urlsplit(f"//{authority}")
    if not parsed.hostname:
        raise ValueError(f"invalid authority: {authority!r}")
    return parsed.hostname, parsed.port or default_port


def is_loopback_host(host: str) -> bool:
    host = host.strip()
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_unspecified_host(host: str) -> bool:
    if not host:
        return True
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


_START_TIMEOUT_SECONDS = 5


class EgressListener:
    """One proxy listener; ``upstream`` is the user's optional next hop.

    Loopback and unauthenticated by default (Chromium cannot send proxy
    credentials). A caller serving a browser in another container passes
    ``bind_host``; off loopback, every request must carry this listener's
    random Basic credential, which ``proxy_url_for_remote`` embeds.
    """

    def __init__(
        self,
        upstream: str | None = None,
        *,
        bind_host: str = "127.0.0.1",
        advertise_host: str | None = None,
        unauthenticated_limit: int = UNAUTHENTICATED_LIMIT,
        resolve: HostResolver = UrlGuard.resolve_host,
        connect: Connector = _open_tcp,
    ) -> None:
        self._resolve = resolve
        self._connect = connect
        bind_host = bind_host.strip()
        self._bind_host = bind_host
        self._advertise_host = (advertise_host or "").strip() or None
        self._unauthenticated_limit = unauthenticated_limit
        self._unauthenticated = 0  # loop-thread only
        self._credential: str | None = (
            None if is_loopback_host(bind_host) else secrets.token_urlsafe(32)
        )
        if (
            self._credential is not None
            and self._advertise_host is None
            and _is_unspecified_host(bind_host)
        ):
            raise ValueError("a wildcard bind_host needs an advertise_host")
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
        # Loop-thread only: per-scrape pins (failures are not kept) and slots.
        self._pins: dict[tuple[str, int], asyncio.Future[PinnedHost]] = {}
        self._dns_slots = asyncio.Semaphore(DNS_SLOTS_PER_LISTENER)
        # The listener logs from its loop and DNS threads, which never see the
        # caller's request context; ``attach_request`` re-captures it.
        self._log_fields = request_log_fields()
        self._stats: Counter[str] = Counter()
        self._upstream_status: str | None = None
        self._closed = False
        self._loop = _shared_loop()
        starting = asyncio.run_coroutine_threadsafe(
            asyncio.start_server(
                self._handle, self._bind_host or None, 0, limit=_HEAD_LIMIT
            ),
            self._loop,
        )
        try:
            self._server = starting.result(timeout=_START_TIMEOUT_SECONDS)
        except BaseException:
            # A start that outlives the wait must not bind later.
            if not starting.cancel() and starting.exception() is None:
                late = starting.result()
                self._loop.call_soon_threadsafe(late.close)
            raise
        self.port: int = self._server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        self._require_loopback()
        return f"http://127.0.0.1:{self.port}"

    def _require_loopback(self) -> None:
        if self._credential is not None:
            raise RuntimeError(
                "listener is bound off loopback; use proxy_url_for_remote()"
            )

    def proxy_url_for_remote(self) -> str:
        """Proxy URL for a browser in another container.

        Off loopback the URL embeds this listener's secret credential: never
        log it, put it in an error message, or persist it.
        """
        host = self._advertise_host or self._bind_host
        if ":" in host:
            host = f"[{host}]"
        auth = f"{_REMOTE_USER}:{self._credential}@" if self._credential else ""
        return f"http://{auth}{host}:{self.port}"

    def _authorized(self, header_lines: list[str]) -> bool:
        if self._credential is None:
            return True
        expected = base64.b64encode(f"{_REMOTE_USER}:{self._credential}".encode())
        for line in header_lines:
            name, _, value = line.partition(":")
            if name.strip().lower() != "proxy-authorization":
                continue
            scheme, _, token = value.strip().partition(" ")
            if scheme.lower() == "basic" and hmac.compare_digest(
                token.strip().encode("latin-1"), expected
            ):
                return True
        return False

    @property
    def chrome_arguments(self) -> list[str]:
        # Chromium bypasses proxies for loopback unless told otherwise; QUIC
        # would also skip the guard. WebRTC UDP is closed by ``seed_profile``.
        self._require_loopback()
        return [
            f"--proxy-server={self.url}",
            "--proxy-bypass-list=<-loopback>",
            "--disable-quic",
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

    def main_frame_block(self, navigation_hosts: Iterable[str]) -> str | None:
        """Reason when a host of the page's own navigation chain was refused.

        Only hosts the main frame navigated to (target plus redirect hops)
        count; refused sub-requests never turn into an SSRF error.
        """
        blocked = self.blocked
        for host in navigation_hosts:
            if (reason := blocked.get(host.lower().rstrip("."))) is not None:
                return reason
        return None

    def attach_request(self) -> None:
        """Tag later egress events with the current request (warm spares)."""
        self._log_fields = request_log_fields()

    def close(self) -> None:
        def _shutdown() -> None:
            self._server.close()
            self._server.close_clients()

        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(_shutdown)
        with self._blocked_lock:
            if self._closed:
                return
            self._closed = True
            stats = dict(self._stats)
        self._log_summary(stats)

    def _log_summary(self, stats: dict[str, int]) -> None:
        """One event per listener (scrape) when anything was refused or failed."""
        if not any(v for k, v in stats.items() if k != "lookups"):
            return
        degraded = stats.get("upstream_refused", 0) or stats.get("dns_timeouts", 0)
        log_event(
            logger,
            logging.WARNING if degraded else logging.INFO,
            "egress_summary",
            upstream_configured=self._upstream_host is not None,
            upstream_status=self._upstream_status,
            lookups=stats.get("lookups", 0),
            blocked_connections=stats.get("blocked_connections", 0),
            blocked_unrecorded=stats.get("blocked_unrecorded", 0),
            dns_timeouts=stats.get("dns_timeouts", 0),
            dns_failures=stats.get("dns_failures", 0),
            connect_failures=stats.get("connect_failures", 0),
            upstream_refused=stats.get("upstream_refused", 0),
            request_id=self._log_fields.get("request_id"),
            host=self._log_fields.get("host"),
        )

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
        key = host.lower().rstrip(".")
        # One entry per host, first reason kept; once full, new hosts are still
        # refused but not recorded, so a flood can never evict an earlier
        # (typically main-frame) hit.
        with self._blocked_lock:
            self._stats["blocked_connections"] += 1
            first = key not in self._blocked
            if first and len(self._blocked) >= BLOCKED_LEDGER_LIMIT:
                self._stats["blocked_unrecorded"] += 1
                first = False
            elif first:
                self._blocked[key] = reason
        # Logged once per host and attempt; repeats only count in the summary.
        if first:
            log_event(
                logger,
                logging.WARNING,
                "egress_blocked",
                dest_host=host,
                dest_port=port,
                reason=reason,
                request_id=self._log_fields.get("request_id"),
                host=self._log_fields.get("host"),
            )
        raise EgressBlockedError(reason)

    async def _pin(self, host: str, port: int) -> PinnedHost:
        """Resolve once per scrape; concurrent connections share one lookup.

        A pinned answer is reused for the listener's lifetime (one scrape), so
        a page's many connections cost one lookup per host. Refusals and
        failures are dropped, so each attempt re-records its blocks.
        """
        key = (host.lower().rstrip("."), port)
        pinned = self._pins.get(key)
        if pinned is None:
            pinned = asyncio.ensure_future(
                asyncio.wait_for(self._lookup(host, port), RESOLVE_TIMEOUT_SECONDS)
            )
            self._pins[key] = pinned
            self._count("lookups")
            pinned.add_done_callback(partial(self._forget_failed, key))
        return await asyncio.shield(pinned)

    def _forget_failed(
        self, key: tuple[str, int], pinned: asyncio.Future[PinnedHost]
    ) -> None:
        if pinned.cancelled():
            self._pins.pop(key, None)
            return
        error = pinned.exception()
        if error is None:
            return
        self._pins.pop(key, None)
        if isinstance(error, TimeoutError):
            self._count("dns_timeouts")
        elif not isinstance(error, EgressBlockedError):
            self._count("dns_failures")

    def _count(self, stat: str) -> None:
        with self._blocked_lock:
            self._stats[stat] += 1

    async def _lookup(self, host: str, port: int) -> PinnedHost:
        loop = asyncio.get_running_loop()
        await self._dns_slots.acquire()
        job = _dns_executor.submit(self._decide, host, port)
        # Free the slot when the thread returns, not when the caller gives up.
        job.add_done_callback(
            lambda _: loop.call_soon_threadsafe(self._dns_slots.release)
        )
        return await asyncio.wrap_future(job)

    async def _pinned_connect(self, host: str, port: int) -> Streams:
        pinned = await self._pin(host, port)
        last_error: OSError | None = None
        for address in pinned.addresses:
            try:
                return await self._connect(str(address), port)
            except OSError as exc:
                last_error = exc
        self._count("connect_failures")
        raise last_error or OSError(f"no address for {host}")

    async def _open_destination(self, host: str, port: int) -> tuple[Streams, str]:
        """Open the next hop; returns streams and the authority for the upstream."""
        if self._upstream_host is None:
            streams = await self._pinned_connect(host, port)
            return streams, ""
        # The destination must still pass the local check, but the upstream gets
        # the hostname: it resolves on its own network, which cannot reach ours,
        # and TLS-inspecting or geo-routing upstreams need the name. The upstream
        # hop itself is pinned like any destination.
        await self._pin(host, port)
        streams = await self._pinned_connect(self._upstream_host, self._upstream_port)
        return streams, _authority(host, port)

    def _proxy_auth_line(self) -> str:
        if self._upstream_auth is None:
            return ""
        return f"Proxy-Authorization: Basic {self._upstream_auth}\r\n"

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        counted = self._credential is not None
        try:
            if counted:
                if self._unauthenticated >= self._unauthenticated_limit:
                    return
                self._unauthenticated += 1
            head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_SECONDS
            )
            request_line, *header_lines = head.decode("latin-1").split("\r\n")
            authorized = self._authorized(header_lines)
            if counted:
                self._unauthenticated -= 1
                counted = False
            if not authorized:
                writer.write(_PROXY_AUTH_REQUIRED)
                return
            method, target, version = request_line.split(" ", 2)
            if method.upper() == "CONNECT":
                host, port = _split_authority(target, 443)
                (up_reader, up_writer), authority = await self._open_destination(
                    host, port
                )
                if self._upstream_host is not None:
                    up_writer.write(
                        (
                            f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
                            f"{self._proxy_auth_line()}\r\n"
                        ).encode("latin-1")
                    )
                    reply = await asyncio.wait_for(
                        up_reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_SECONDS
                    )
                    if (status := reply.split(b" ", 2)[1:2]) != [b"200"]:
                        # e.g. 407 bad credentials or 402 quota: the operator's
                        # proxy, not the target, refused the tunnel.
                        self._count("upstream_refused")
                        self._upstream_status = (
                            status[0].decode("latin-1") if status else "invalid"
                        )
                        up_writer.close()
                        writer.write(_BAD_GATEWAY)
                        return
                writer.write(_ESTABLISHED)
            else:
                parsed = urlsplit(target)
                if parsed.scheme != "http" or not parsed.hostname:
                    raise ValueError(f"unsupported proxy target: {target!r}")
                (up_reader, up_writer), authority = await self._open_destination(
                    parsed.hostname, parsed.port or 80
                )
                origin = parsed.path or "/"
                if parsed.query:
                    origin = f"{origin}?{parsed.query}"
                if self._upstream_host is None:
                    line = f"{method} {origin} {version}\r\n"
                else:
                    line = (
                        f"{method} http://{authority}{origin} {version}\r\n"
                        f"{self._proxy_auth_line()}"
                    )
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
            if counted:
                self._unauthenticated -= 1
            writer.close()


def seed_profile(profile_dir: Path) -> None:
    """Restrict WebRTC to proxied transports before Chromium starts.

    WebRTC sends STUN/TURN over raw UDP to page-chosen addresses, which no
    HTTP proxy sees. ``--force-webrtc-ip-handling-policy`` is ignored by the
    bundled Chromium, so the policy is set in the profile's preferences; with
    no UDP proxy, WebRTC then gathers no candidates at all.
    """
    prefs_path = profile_dir / "Default" / "Preferences"
    prefs_path.parent.mkdir(parents=True, exist_ok=True)
    prefs: dict[str, Any] = (
        json.loads(prefs_path.read_text()) if prefs_path.exists() else {}
    )
    prefs["webrtc"] = {
        **prefs.get("webrtc", {}),
        "ip_handling_policy": "disable_non_proxied_udp",
        "multiple_routes_enabled": False,
        "nonproxied_udp_enabled": False,
    }
    prefs_path.write_text(json.dumps(prefs))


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
