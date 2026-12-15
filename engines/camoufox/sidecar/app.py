"""HTTP layer: validates the contract, caps concurrency, delegates to a BrowserBackend."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from render_contract import (
    HEALTH_PATH,
    RENDER_PATH,
    RenderError,
    RenderRequest,
    RenderResponse,
)
from sidecar.backend import BrowserBackend
from sidecar.settings import Settings


def create_app(backend: BrowserBackend, settings: Settings) -> FastAPI:
    in_flight = 0

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await backend.start()
        try:
            yield
        finally:
            await backend.close()

    app = FastAPI(title="camoufox-render-sidecar", lifespan=lifespan)

    @app.get(HEALTH_PATH)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # A missing context or context.proxy_url is rejected by the contract itself (422).
    @app.post(RENDER_PATH, response_model=RenderResponse)
    async def render(request: RenderRequest) -> JSONResponse:
        nonlocal in_flight
        if in_flight >= settings.max_concurrency:
            body = RenderResponse(error=RenderError(kind="overloaded", phase="queue"))
            return JSONResponse(body.model_dump(mode="json"), status_code=429)
        in_flight += 1
        try:
            result = await backend.render(request)
        finally:
            in_flight -= 1
        return JSONResponse(result.model_dump(mode="json"))

    return app
