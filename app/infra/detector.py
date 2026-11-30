"""Anti-bot challenge detection from HTML and driver signals."""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass

from app.engine.driver_protocol import DriverProtocol
from app.logging_config import get_logger, log_event
from app.schemas.response import ChallengeSignal

logger = get_logger()


@dataclass(frozen=True, slots=True)
class _Signature:
    """Vendor interstitial: ``min_matches`` distinct markers must all appear."""

    min_matches: int
    markers: tuple[tuple[str, re.Pattern[str]], ...]


def _lit(text: str) -> tuple[str, re.Pattern[str]]:
    return text, re.compile(re.escape(text), re.IGNORECASE)


# Mirrors html2rss BlockedSurface (tests/fixtures/challenge/). Cloudflare injects
# ``cdn-cgi/challenge-platform`` scripts into ordinary pages, so no single
# marker there is proof of a challenge; "Just a moment..." counts only as a title.
_SIGNATURES: tuple[_Signature, ...] = (
    _Signature(
        2,
        (
            (
                "Just a moment...",
                re.compile(r"<title>\s*just a moment\.\.\.\s*</title>", re.IGNORECASE),
            ),
            _lit("checking your browser before accessing"),
            _lit("Enable JavaScript and cookies to continue"),
            _lit("cdn-cgi/challenge-platform"),
            _lit("cf-challenge"),
            _lit("cloudflare ray id"),
        ),
    ),
    _Signature(
        2, (_lit("captcha-delivery.com"), _lit("DataDome"), _lit("interstitial"))
    ),
    _Signature(
        1,
        (
            _lit("Vercel Security Checkpoint"),
            _lit("vercel.com/security"),
            _lit("checking the security"),
        ),
    ),
)

_BLOCK_STATUS_CODES = frozenset({401, 403, 429})


def _html_marker(html: str) -> str | None:
    """First matched marker of the first vendor signature that is satisfied."""
    for signature in _SIGNATURES:
        hits = [label for label, rx in signature.markers if rx.search(html)]
        if len(hits) >= signature.min_matches:
            return hits[0]
    return None


_VENDOR_BY_MARKER_PART: tuple[tuple[str, str], ...] = (
    ("captcha-delivery", "datadome"),
    ("datadome", "datadome"),
    ("cf-", "cloudflare"),
    ("cloudflare", "cloudflare"),
    ("just a moment", "cloudflare"),
    ("checking your browser", "cloudflare"),
    ("enable javascript and cookies", "cloudflare"),
    ("cdn-cgi", "cloudflare"),
    ("vercel", "vercel"),
    ("checking the security", "vercel"),
)


def describe_challenge(marker: str | None, *, blocked: bool) -> tuple[str, str]:
    """Bounded ``(vendor, signal)`` labels for telemetry from a matched marker."""
    if marker is None:
        return "unknown", "status" if blocked else "none"
    lowered = marker.lower()
    if lowered.startswith("botasaurus_driver"):
        return "unknown", "driver"
    if lowered == "unreadable_surface":
        return "unknown", "surface"
    signal = "header" if lowered in {"cf-mitigated", "x-datadome"} else "html"
    for part, vendor in _VENDOR_BY_MARKER_PART:
        if part in lowered:
            return vendor, signal
    return "unknown", signal


@dataclass(frozen=True, slots=True)
class ChallengeAssessment:
    blocked_detected: bool
    challenge_detected: bool
    detected_marker: str | None = None

    @property
    def is_clean(self) -> bool:
        return not self.blocked_detected and not self.challenge_detected

    def to_signal(self) -> ChallengeSignal:
        """Convert domain assessment to wire ChallengeSignal DTO."""
        return ChallengeSignal(
            blocked=self.blocked_detected,
            detected=self.challenge_detected,
            marker=self.detected_marker,
        )


UNREADABLE_SURFACE = ChallengeAssessment(
    blocked_detected=True,
    challenge_detected=True,
    detected_marker="unreadable_surface",
)


class ChallengeDetector:
    """Deep module encapsulating anti-bot challenge heuristics, HTTP status codes, and driver checks."""

    @staticmethod
    def _driver_flags_bot(driver: DriverProtocol) -> bool:
        try:
            return driver.is_bot_detected()
        except Exception as exc:
            log_event(
                logger, logging.WARNING, "driver_bot_detection_failed", error=str(exc)
            )
            return False

    @classmethod
    def detect(
        cls,
        html: str,
        status_code: int | None = None,
        driver: DriverProtocol | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> ChallengeAssessment:
        matched_marker: str | None = None
        header_keys = {k.lower(): v for k, v in (headers or {}).items()}

        # 1. Driver-level anti-bot signal (Cloudflare / PerimeterX)
        if driver is not None and cls._driver_flags_bot(driver):
            matched_marker = "botasaurus_driver_bot_detected"

        # 2. HTML text markers (only inspect if driver check did not match)
        if matched_marker is None and html:
            matched_marker = _html_marker(html)

        # 3. Header signals: cf-mitigated is only sent on challenges.
        if matched_marker is None and header_keys.get("cf-mitigated") == "challenge":
            matched_marker = "cf-mitigated"

        status_blocked = status_code in _BLOCK_STATUS_CODES
        # x-datadome also rides on clean responses, so it only labels status blocks.
        if matched_marker is None and status_blocked and "x-datadome" in header_keys:
            matched_marker = "x-datadome"

        challenge_detected = matched_marker is not None
        blocked_detected = challenge_detected or status_blocked

        return ChallengeAssessment(
            blocked_detected=blocked_detected,
            challenge_detected=challenge_detected,
            detected_marker=matched_marker,
        )
