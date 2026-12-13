"""SSRF guardrails for scrape target and proxy URLs."""

import ipaddress
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urlparse, urlsplit

_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")
# Not globally routable, yet missed by the stdlib ``is_*`` flags.
_EXTRA_BLOCKED_NETWORKS = (
    # RFC 6598 shared space (CGNAT); cloud-internal (e.g. 100.100.100.200).
    ipaddress.ip_network("100.64.0.0/10"),
    # Deprecated 6to4 relay anycast (RFC 7526).
    ipaddress.ip_network("192.88.99.0/24"),
    # ORCHIDv2 (RFC 7343), non-routable identifiers.
    ipaddress.ip_network("2001:20::/28"),
    # Deprecated IPv6 site-local (RFC 3879).
    ipaddress.ip_network("fec0::/10"),
)
# Local and cloud-metadata names, refused before resolution.
_BLOCKED_HOSTNAMES = frozenset({"localhost", "metadata.google.internal"})

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
# (scheme, host, port): the scope of caller-supplied request headers.
type Origin = tuple[str, str, int]
type Resolver = Callable[[str, int | None], Sequence[str]]


def system_resolve(host: str, port: int | None) -> list[str]:
    """Resolve every address for ``host``; raises ``socket.gaierror``."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos if info[4]]


DEFAULT_PORTS = {"http": 80, "https": 443}


def url_origin(url: str) -> Origin | None:
    """``(scheme, host, port)`` of an http(s) URL; ``None`` when it has none."""
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in DEFAULT_PORTS or not parts.hostname:
            return None
        port = parts.port if parts.port is not None else DEFAULT_PORTS[scheme]
    except ValueError:
        return None
    return scheme, parts.hostname, port


@dataclass(frozen=True, slots=True)
class ValidationResult:
    is_allowed: bool
    status_code: int = 200
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class PinnedHost:
    """Addresses checked for ``host``; callers connect to these, never re-resolve."""

    host: str
    addresses: tuple[IPAddress, ...]


class UrlGuard:
    """Deep module enforcing network security and SSRF prevention guardrails."""

    @classmethod
    def is_blocked_ip(cls, ip: IPAddress) -> bool:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return cls.is_blocked_ip(ip.ipv4_mapped)
        if isinstance(ip, ipaddress.IPv6Address) and ip in _NAT64_WELL_KNOWN_PREFIX:
            try:
                embedded_ipv4 = ipaddress.IPv4Address(ip.packed[-4:])
                return cls.is_blocked_ip(embedded_ipv4)
            except ValueError:
                return True

        return (
            ip.is_loopback
            or any(ip in network for network in _EXTRA_BLOCKED_NETWORKS)
            or ip.is_private
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )

    @classmethod
    def validate(cls, raw_url: str) -> ValidationResult:
        parsed = urlparse(raw_url)
        if parsed.scheme not in {"http", "https"}:
            return ValidationResult(
                is_allowed=False,
                status_code=400,
                error_message="Only http/https URLs are allowed",
            )

        host = parsed.hostname
        if not host:
            return ValidationResult(
                is_allowed=False,
                status_code=400,
                error_message="URL must include a hostname",
            )

        decision = cls.resolve_host(host, parsed.port)
        if isinstance(decision, ValidationResult):
            return decision
        return ValidationResult(is_allowed=True, status_code=200, error_message=None)

    @classmethod
    def resolve_host(
        cls, host: str, port: int | None, resolver: Resolver = system_resolve
    ) -> PinnedHost | ValidationResult:
        """Resolve ``host`` once and allow it only if every address is public."""
        normalized_host = host.strip().strip("[]").lower().rstrip(".")
        if normalized_host in _BLOCKED_HOSTNAMES or normalized_host.endswith(
            ".localhost"
        ):
            return ValidationResult(
                is_allowed=False,
                status_code=403,
                error_message="Target hostname is blocked",
            )

        try:
            ip_texts = resolver(normalized_host, port)
        except OSError, UnicodeError:
            return ValidationResult(
                is_allowed=False,
                status_code=400,
                error_message="Hostname could not be resolved",
            )

        addresses: list[IPAddress] = []
        for ip_text in dict.fromkeys(ip_texts):
            try:
                ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
            except ValueError:
                continue
            if cls.is_blocked_ip(ip):
                return ValidationResult(
                    is_allowed=False,
                    status_code=403,
                    error_message=f"Target resolved to blocked IP address: {ip_text}",
                )
            addresses.append(ip)
        if not addresses:
            return ValidationResult(
                is_allowed=False,
                status_code=400,
                error_message="Hostname could not be resolved",
            )
        return PinnedHost(host=normalized_host, addresses=tuple(addresses))

    @classmethod
    def validate_proxy(cls, proxy_url: str) -> ValidationResult:
        # The egress proxy chains to plain-HTTP upstreams only.
        if urlparse(proxy_url).scheme != "http":
            return ValidationResult(
                is_allowed=False,
                status_code=400,
                error_message="Proxy URL is invalid or blocked: Only http:// proxy URLs are supported",
            )
        result = cls.validate(proxy_url)
        if not result.is_allowed:
            return ValidationResult(
                is_allowed=False,
                status_code=result.status_code,
                error_message=f"Proxy URL is invalid or blocked: {result.error_message}",
            )
        return result
