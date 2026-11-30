import unittest
from unittest.mock import MagicMock

from app.infra.detector import ChallengeDetector, describe_challenge


class ChallengeDetectorUnitTests(unittest.TestCase):
    def test_detects_challenge_marker(self):
        res = ChallengeDetector.detect(
            "<title>Just a moment...</title>cf-challenge", 200
        )
        self.assertTrue(res.challenge_detected)
        self.assertTrue(res.blocked_detected)
        self.assertEqual(res.detected_marker, "Just a moment...")
        self.assertFalse(res.is_clean)

    def test_single_cloudflare_marker_is_not_a_challenge(self):
        for html in (
            "<html><body>Just a moment... said the host</body></html>",
            "<title>Just a moment...</title>",
            "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>",
            "<p>Cloudflare Ray ID: abc</p>",
        ):
            with self.subTest(html=html):
                self.assertTrue(ChallengeDetector.detect(html, 200).is_clean)

    def test_two_cloudflare_markers_are_a_challenge(self):
        res = ChallengeDetector.detect(
            "<title> Just a moment... </title><script src='/cdn-cgi/challenge-platform/x'>",
            200,
        )
        self.assertEqual(res.detected_marker, "Just a moment...")

    def test_passive_script_does_not_hide_status_block(self):
        html = "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>"
        self.assertTrue(ChallengeDetector.detect(html, 403).blocked_detected)

    def test_detects_http_status_block_without_marker(self):
        res = ChallengeDetector.detect("<html>Forbidden</html>", 403)
        self.assertFalse(res.challenge_detected)
        self.assertTrue(res.blocked_detected)
        self.assertIsNone(res.detected_marker)
        self.assertFalse(res.is_clean)

    def test_cf_mitigated_header_is_challenge_even_on_200(self):
        res = ChallengeDetector.detect(
            "<html>ok</html>", 200, headers={"CF-Mitigated": "challenge"}
        )
        self.assertTrue(res.challenge_detected)
        self.assertEqual(res.detected_marker, "cf-mitigated")

    def test_x_datadome_header_only_labels_status_blocks(self):
        headers = {"x-datadome": "protected"}
        clean = ChallengeDetector.detect("<html>ok</html>", 200, headers=headers)
        self.assertTrue(clean.is_clean)
        blocked = ChallengeDetector.detect("<html>no</html>", 403, headers=headers)
        self.assertEqual(blocked.detected_marker, "x-datadome")

    def test_describe_challenge_vendor_and_signal(self):
        cases = {
            "captcha-delivery.com": ("datadome", "html"),
            "x-datadome": ("datadome", "header"),
            "cf-mitigated": ("cloudflare", "header"),
            "Just a moment...": ("cloudflare", "html"),
            "Vercel Security Checkpoint": ("vercel", "html"),
            "botasaurus_driver_bot_detected": ("unknown", "driver"),
            "unreadable_surface": ("unknown", "surface"),
        }
        for marker, expected in cases.items():
            with self.subTest(marker=marker):
                self.assertEqual(describe_challenge(marker, blocked=True), expected)
        self.assertEqual(describe_challenge(None, blocked=True), ("unknown", "status"))
        self.assertEqual(describe_challenge(None, blocked=False), ("unknown", "none"))

    def test_clean_response(self):
        res = ChallengeDetector.detect("<html><h1>Hello</h1></html>", 200)
        self.assertTrue(res.is_clean)
        self.assertFalse(res.blocked_detected)
        self.assertFalse(res.challenge_detected)

    def test_driver_bot_detection_integration(self):
        mock_driver = MagicMock()
        mock_driver.is_bot_detected.return_value = True

        res = ChallengeDetector.detect(
            "<html><body>Clean page</body></html>", 200, driver=mock_driver
        )
        self.assertTrue(res.challenge_detected)
        self.assertTrue(res.blocked_detected)
        self.assertEqual(res.detected_marker, "botasaurus_driver_bot_detected")
