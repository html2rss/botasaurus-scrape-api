"""Pure request-routing decisions, kept free of Playwright so they test without a browser."""

from urllib.parse import urlsplit

GOOGLE_REFERER = "https://www.google.com/"
_IMAGE_TYPES = frozenset({"image", "imageset", "media"})
_CSS_TYPES = frozenset({"stylesheet"})


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def origin_matches(url: str, origin: str) -> bool:
    """Exact origin match only: subdomains and other ports do not match."""
    return origin_of(url) == origin.rstrip("/").lower()


def should_block(
    resource_type: str, *, block_images: bool, block_images_and_css: bool
) -> bool:
    if block_images_and_css:
        return resource_type in _IMAGE_TYPES | _CSS_TYPES
    if block_images:
        return resource_type in _IMAGE_TYPES
    return False


def referer_for(strategy: str) -> str | None:
    return GOOGLE_REFERER if strategy in ("google_get", "google_get_bypass") else None
