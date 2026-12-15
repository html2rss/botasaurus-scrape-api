from enum import StrEnum


class ExecutionMode(StrEnum):
    AUTO = "auto"
    REQUEST = "request"
    BROWSER = "browser"


class NavigationMode(StrEnum):
    AUTO = "auto"
    GET = "get"
    GOOGLE_GET = "google_get"
    GOOGLE_GET_BYPASS = "google_get_bypass"


class EngineName(StrEnum):
    """Browser engine behind the browser tier; one per warm spare and scrape."""

    BOTASAURUS = "botasaurus"
    CAMOUFOX = "camoufox"


class ExecutionTier(StrEnum):
    HTTP_REQUEST = "http_request"
    BROWSER_DRIVER = "browser_driver"


class ErrorCategory(StrEnum):
    TIMEOUT = "timeout"
    CHALLENGE_BLOCK = "challenge_block"
    NAVIGATION_ERROR = "navigation_error"
    METADATA_ERROR = "metadata_error"
    VALIDATION = "validation"


class WallPhase(StrEnum):
    """Wall-time buckets logged on ``scrape_finished`` as ``<value>_ms``."""

    QUEUE = "queue"
    HTTP_TIER = "http_tier"
    BOOT = "boot"
    NAVIGATE = "navigate"
    WAIT = "wait"
    BYPASS = "bypass"
    HARVEST = "harvest"


class TimeoutPhase(StrEnum):
    QUEUE = "queue"
    BOOT = "boot"
    WORK = "work"
