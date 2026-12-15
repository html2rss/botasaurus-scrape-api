"""Engine-neutral render contract shared by the API and engine sidecars."""

from render_contract.v1 import (
    HEALTH_PATH,
    RENDER_PATH,
    BrowserContextOptions,
    DocumentInfo,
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
    "HEALTH_PATH",
    "RENDER_PATH",
    "BrowserContextOptions",
    "DocumentInfo",
    "OriginHeaders",
    "PhaseMs",
    "RenderError",
    "RenderRequest",
    "RenderResponse",
    "RenderSignals",
    "WaitSpec",
    "XhrRecord",
]
