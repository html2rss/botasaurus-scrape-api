import ipaddress
import unittest

from app.security import UrlGuard
from app.security.url_guard import url_origin


class UrlOriginTests(unittest.TestCase):
    def test_http_and_https_origins_use_the_effective_port(self) -> None:
        self.assertEqual(
            url_origin("https://Example.com/a"), ("https", "example.com", 443)
        )
        self.assertEqual(
            url_origin("http://example.com:8080/"), ("http", "example.com", 8080)
        )
        self.assertEqual(
            url_origin("http://example.com:0/"), ("http", "example.com", 0)
        )

    def test_other_schemes_have_no_origin(self) -> None:
        for url in (
            "ftp://example.com:21/",
            "ws://example.com:80/",
            "data:text/plain,x",
        ):
            with self.subTest(url=url):
                self.assertIsNone(url_origin(url))


class UrlGuardUnitTests(unittest.TestCase):
    def test_validate_rejects_non_http_schemes(self):
        res = UrlGuard.validate("ftp://example.com/file")
        self.assertFalse(res.is_allowed)
        self.assertEqual(res.status_code, 400)
        error_message = res.error_message
        assert error_message is not None
        self.assertIn("Only http/https", error_message)

    def test_validate_rejects_missing_hostname(self):
        res = UrlGuard.validate("http://")
        self.assertFalse(res.is_allowed)
        self.assertEqual(res.status_code, 400)

    def test_validate_rejects_localhost(self):
        res = UrlGuard.validate("http://localhost:8080/test")
        self.assertFalse(res.is_allowed)
        self.assertEqual(res.status_code, 403)

    def test_validate_proxy_rejects_blocked_host(self):
        res = UrlGuard.validate_proxy("http://127.0.0.1:8080")
        self.assertFalse(res.is_allowed)
        self.assertEqual(res.status_code, 403)
        error_message = res.error_message
        assert error_message is not None
        self.assertIn("Proxy URL is invalid or blocked", error_message)

    def test_is_blocked_ip_allows_well_known_nat64_prefix(self):
        nat64_ip = ipaddress.ip_address("64:ff9b::3691:8e03")
        self.assertFalse(UrlGuard.is_blocked_ip(nat64_ip))

    def test_is_blocked_ip_still_blocks_loopback(self):
        loopback = ipaddress.ip_address("127.0.0.1")
        self.assertTrue(UrlGuard.is_blocked_ip(loopback))


class UrlGuardResolveHostTests(unittest.TestCase):
    def test_cgnat_shared_address_space_is_blocked(self):
        self.assertTrue(UrlGuard.is_blocked_ip(ipaddress.ip_address("100.100.100.200")))
        self.assertTrue(UrlGuard.is_blocked_ip(ipaddress.ip_address("100.64.0.1")))
        self.assertFalse(UrlGuard.is_blocked_ip(ipaddress.ip_address("100.128.0.1")))

    def test_non_routable_ranges_missed_by_stdlib_are_blocked(self):
        for text in ("192.88.99.1", "2001:20::1", "fec0::1"):
            with self.subTest(ip=text):
                self.assertTrue(UrlGuard.is_blocked_ip(ipaddress.ip_address(text)))

    def test_cloud_metadata_hostname_is_blocked_before_resolution(self):
        decision = UrlGuard.resolve_host(
            "Metadata.Google.Internal.", 80, resolver=lambda _h, _p: ["93.184.215.14"]
        )
        self.assertEqual(getattr(decision, "status_code", None), 403)

    def test_ipv4_mapped_ipv6_is_blocked(self):
        self.assertTrue(
            UrlGuard.is_blocked_ip(ipaddress.ip_address("::ffff:169.254.169.254"))
        )

    def test_any_blocked_address_blocks_the_host(self):
        decision = UrlGuard.resolve_host(
            "mixed.example", 443, resolver=lambda _h, _p: ["93.184.215.14", "10.0.0.5"]
        )
        self.assertFalse(getattr(decision, "is_allowed", True))
        self.assertEqual(getattr(decision, "status_code", None), 403)

    def test_public_host_is_pinned_to_resolved_addresses(self):
        decision = UrlGuard.resolve_host(
            "pub.example", 80, resolver=lambda _h, _p: ["93.184.215.14"]
        )
        self.assertEqual(
            getattr(decision, "addresses", None),
            (ipaddress.ip_address("93.184.215.14"),),
        )

    def test_validate_proxy_rejects_non_http_scheme(self):
        res = UrlGuard.validate_proxy("https://proxy.example:8443")
        self.assertFalse(res.is_allowed)
        self.assertEqual(res.status_code, 400)
