"""HTTP layer: validates the contract, caps concurrency, delegates to a BrowserBackend.

/v1/render is unauthenticated by design: it must only be reachable on the internal network.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from render_contract import (
    HEALTH_PATH,
    RENDER_PATH,
    HealthResponse,
    RenderError,
    RenderRequest,
    RenderResponse,
)
from sidecar.backend import BrowserBackend
from sidecar.settings import Settings


def _overloaded() -> JSONResponse:
    body = RenderResponse(error=RenderError(kind="overloaded", phase="queue"))
    return JSONResponse(body.model_dump(mode="json"), status_code=429)


def create_app(backend: BrowserBackend, settings: Settings) -> FastAPI:
    in_flight = 0

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await backend.start()
        try:
            yield
        finally:
            await backend.close()

    app = FastAPI(title="camoucat-render-sidecar", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default body echoes `input`, which would carry proxy credentials.
        detail = [
            {"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()
        ]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.get(HEALTH_PATH)
    async def healthz() -> JSONResponse:
        healthy = backend.is_healthy()
        body = HealthResponse(status="ok" if healthy else "unhealthy")
        return JSONResponse(
            body.model_dump(mode="json"), status_code=200 if healthy else 503
        )

    # A missing context or context.proxy_url is rejected by the contract itself (422).
    @app.post(RENDER_PATH, response_model=RenderResponse)
    async def render(request: RenderRequest) -> JSONResponse:
        nonlocal in_flight
        if in_flight >= settings.max_concurrency:
            return _overloaded()
        in_flight += 1
        try:
            result = await backend.render(request)
        finally:
            in_flight -= 1
        if result.error and result.error.kind == "overloaded":
            return _overloaded()
        return JSONResponse(result.model_dump(mode="json"))

    return app
