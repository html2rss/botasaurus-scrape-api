"""Render contract v1: the single owner of the sidecar wire shape.

Importable on Python 3.14 (sidecar) and 3.15 (API); depends only on pydantic.
Policy (budgets, escalation, SSRF, challenge detection) stays in the API.

Rollout order: deploy the API (the contract consumer) before the sidecar. Every
model forbids extra fields, responses included, so a sidecar that adds a response
field would be rejected by an API still on the older contract. Additive changes ship
to the API first; the sidecar starts emitting them only afterwards. Breaking changes
get a new path version (`/v2/render`) served next to this one.
"""

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

RENDER_PATH = "/v1/render"
HEALTH_PATH = "/healthz"
CONTRACT_VERSION = "1"
MAX_STEP_BUDGET_S = 120.0

Strategy = Literal["get", "google_get", "google_get_bypass"]
WaitUntil = Literal["commit", "domcontentloaded", "load", "networkidle"]
ErrorKind = Literal["timeout", "navigation", "crashed", "overloaded"]
ErrorPhase = Literal["navigate", "wait", "bypass", "harvest", "queue"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WaitSpec(_Model):
    selector: str = Field(min_length=1)
    timeout_s: float = Field(default=10.0, gt=0)


class OriginHeaders(_Model):
    """Extra headers sent only to requests whose origin equals `origin` exactly."""

    origin: str = Field(min_length=1)
    headers: dict[str, str] = Field(default_factory=dict)


class WindowSize(_Model):
    width: int = Field(gt=0, le=10000)
    height: int = Field(gt=0, le=10000)


class CookieSpec(_Model):
    name: str
    value: str
    domain: str | None = None
    path: str = "/"
    url: str | None = None
    secure: bool = False
    http_only: bool = False
    expires: float | None = None
    same_site: Literal["Strict", "Lax", "None"] | None = None


class BrowserContextOptions(_Model):
    proxy_url: str = Field(min_length=1)
    window_size: WindowSize | None = None
    lang: str | None = None
    timezone: str | None = None
    block_images: bool = False
    block_images_and_css: bool = False
    cookies: list[CookieSpec] = Field(default_factory=list[CookieSpec])
    origin_headers: OriginHeaders | None = None
    tracker_block_patterns: list[str] = Field(default_factory=list)
    wait_until: WaitUntil = "domcontentloaded"


class RenderRequest(_Model):
    url: str = Field(min_length=1)
    strategy: Strategy = "get"
    step_budget_s: float = Field(default=30.0, gt=0, le=MAX_STEP_BUDGET_S)
    wait: WaitSpec | None = None
    scroll: bool = False
    harvest_xhr: bool = False
    context: BrowserContextOptions

    @field_validator("url")
    @classmethod
    def _http_only(cls, value: str) -> str:
        if urlsplit(value).scheme not in ("http", "https"):
            raise ValueError("url must be http or https")
        return value


class DocumentInfo(_Model):
    status: int | None = None
    headers: dict[str, str] = Field(default_factory=dict)


class XhrRecord(_Model):
    url: str
    method: str = "GET"
    status: int | None = None
    content_type: str | None = None
    body: str | None = None


class PhaseMs(_Model):
    navigate: int = 0
    wait: int = 0
    bypass: int = 0
    harvest: int = 0


class RenderSignals(_Model):
    bypass_supported: bool = False
    bypass_attempted: bool = False


class RenderError(_Model):
    kind: ErrorKind
    phase: ErrorPhase
    message: str | None = None


class RenderResponse(_Model):
    html: str = ""
    final_url: str = ""
    document: DocumentInfo = Field(default_factory=DocumentInfo)
    xhr: list[XhrRecord] = Field(default_factory=list[XhrRecord])
    cookies: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    phase_ms: PhaseMs = Field(default_factory=PhaseMs)
    signals: RenderSignals = Field(default_factory=RenderSignals)
    error: RenderError | None = None


class HealthResponse(_Model):
    status: Literal["ok", "unhealthy"]
    contract_version: str = CONTRACT_VERSION
