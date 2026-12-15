"""The one place that scrubs proxy credentials out of text that leaves the sidecar."""

import re
from urllib.parse import unquote, urlsplit

_URL_USERINFO = re.compile(r"(?<=//)[^/@\s]+(?=@)")


def proxy_secrets(proxy_url: str) -> tuple[str, ...]:
    """Every string that must never appear in a message: the URL, its userinfo, user and password."""
    parts = urlsplit(proxy_url)
    found = [proxy_url, parts.username, parts.password]
    found += [unquote(x) for x in (parts.username, parts.password) if x]
    return tuple(sorted({x for x in found if x}, key=len, reverse=True))


def redact(text: str, proxy_url: str | None = None) -> str:
    if proxy_url:
        for secret in proxy_secrets(proxy_url):
            text = text.replace(secret, "***")
    return _URL_USERINFO.sub("***", text)
