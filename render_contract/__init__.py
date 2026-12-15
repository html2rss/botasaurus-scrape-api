"""Engine-neutral render contract shared by the API and engine sidecars."""

from render_contract.v1 import (
    CONTRACT_VERSION,
    HEALTH_PATH,
    MAX_STEP_BUDGET_S,
    RENDER_PATH,
    BrowserContextOptions,
    DocumentInfo,
    HealthResponse,
    OriginHeaders,
    PhaseMs,
    RenderError,
    RenderRequest,
    RenderResponse,
    RenderSignals,
    WaitSpec,
    XhrRecord,
)

__all__ = [
    "CONTRACT_VERSION",
    "HEALTH_PATH",
    "MAX_STEP_BUDGET_S",
    "RENDER_PATH",
    "BrowserContextOptions",
    "DocumentInfo",
    "HealthResponse",
    "OriginHeaders",
    "PhaseMs",
    "RenderError",
    "RenderRequest",
    "RenderResponse",
    "RenderSignals",
    "WaitSpec",
    "XhrRecord",
]
