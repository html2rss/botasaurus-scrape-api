import asyncio
import unittest
from typing import Any

from fastapi.testclient import TestClient
from sidecar.app import create_app
from sidecar.settings import Settings

from render_contract import (
    CONTRACT_VERSION,
    PhaseMs,
    RenderError,
    RenderRequest,
    RenderResponse,
    RenderSignals,
)


def payload(**context: Any) -> dict[str, Any]:
    return {
        "url": "https://example.com/",
        "context": {"proxy_url": "http://p:1", **context},
    }


class FakeBackend:
    def __init__(self) -> None:
        self.started = self.closed = False
        self.requests: list[RenderRequest] = []
        self.gate: asyncio.Event | None = None
        self.healthy = True
        self.result_error: RenderError | None = None

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True

    def is_healthy(self) -> bool:
        return self.healthy

    async def render(self, request: RenderRequest) -> RenderResponse:
        self.requests.append(request)
        if self.result_error:
            return RenderResponse(error=self.result_error)
        if self.gate:
            await self.gate.wait()
        return RenderResponse(
            html="<p>hi</p>",
            final_url=request.url,
            phase_ms=PhaseMs(navigate=5),
            signals=RenderSignals(
                bypass_attempted=request.strategy == "google_get_bypass"
            ),
        )


class AppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = FakeBackend()
        self.settings = Settings(max_concurrency=1)
        self.app = create_app(self.backend, self.settings)

    def test_healthz_reports_contract_version_and_503_when_unhealthy(self) -> None:
        with TestClient(self.app) as client:
            ok = client.get("/healthz")
            self.assertEqual(
                ok.json(), {"status": "ok", "contract_version": CONTRACT_VERSION}
            )
            self.backend.healthy = False
            bad = client.get("/healthz")
        self.assertEqual(bad.status_code, 503)
        self.assertEqual(bad.json()["status"], "unhealthy")

    def test_422_body_never_echoes_input(self) -> None:
        secret = "s3cr3t-pw"
        body = {
            "url": "ftp://x/",
            "context": {"proxy_url": f"http://user:{secret}@p:1"},
        }
        with TestClient(self.app) as client:
            r = client.post("/v1/render", json=body)
        self.assertEqual(r.status_code, 422)
        self.assertNotIn(secret, r.text)
        self.assertNotIn("input", r.text)

    def test_backend_overloaded_maps_to_429(self) -> None:
        self.backend.result_error = RenderError(kind="overloaded", phase="queue")
        with TestClient(self.app) as client:
            r = client.post("/v1/render", json=payload())
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["error"]["kind"], "overloaded")

    def test_lifespan_starts_and_closes_backend(self) -> None:
        with TestClient(self.app) as client:
            self.assertTrue(self.backend.started)
            self.assertEqual(client.get("/healthz").status_code, 200)
        self.assertTrue(self.backend.closed)

    def test_render_returns_contract_response(self) -> None:
        with TestClient(self.app) as client:
            r = client.post("/v1/render", json=payload())
        self.assertEqual(r.status_code, 200)
        body = RenderResponse.model_validate(r.json())
        self.assertEqual(body.html, "<p>hi</p>")
        self.assertFalse(body.signals.bypass_supported)
        self.assertIsNone(body.error)

    def test_bypass_strategy_reports_attempt(self) -> None:
        with TestClient(self.app) as client:
            r = client.post(
                "/v1/render", json={**payload(), "strategy": "google_get_bypass"}
            )
        self.assertTrue(r.json()["signals"]["bypass_attempted"])
        self.assertFalse(r.json()["signals"]["bypass_supported"])

    def test_missing_proxy_url_is_422_and_never_reaches_backend(self) -> None:
        with TestClient(self.app) as client:
            for body in (
                {"url": "https://example.com/"},
                {"url": "https://example.com/", "context": {}},
                {"url": "https://example.com/", "context": {"proxy_url": ""}},
            ):
                self.assertEqual(client.post("/v1/render", json=body).status_code, 422)
        self.assertEqual(self.backend.requests, [])

    def test_user_agent_is_rejected(self) -> None:
        with TestClient(self.app) as client:
            r = client.post("/v1/render", json=payload(user_agent="x"))
        self.assertEqual(r.status_code, 422)

    def test_concurrency_cap_returns_429_overloaded(self) -> None:
        async def scenario() -> tuple[int, dict[str, Any]]:
            import httpx

            self.backend.gate = asyncio.Event()
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://t"
            ) as client:
                first = asyncio.create_task(client.post("/v1/render", json=payload()))
                while not self.backend.requests:
                    await asyncio.sleep(0.01)
                second = await client.post("/v1/render", json=payload())
                self.backend.gate.set()
                self.assertEqual((await first).status_code, 200)
                return second.status_code, second.json()

        status, body = asyncio.run(scenario())
        self.assertEqual(status, 429)
        self.assertEqual(body["error"]["kind"], "overloaded")

    def test_slot_is_released_after_a_render(self) -> None:
        with TestClient(self.app) as client:
            for _ in range(3):
                self.assertEqual(
                    client.post("/v1/render", json=payload()).status_code, 200
                )
