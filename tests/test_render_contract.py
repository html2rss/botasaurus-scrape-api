import unittest
from typing import cast

from pydantic import ValidationError

from render_contract import (
    CONTRACT_VERSION,
    HEALTH_PATH,
    MAX_STEP_BUDGET_S,
    RENDER_PATH,
    HealthResponse,
    RenderError,
    RenderRequest,
    RenderResponse,
)


def _request_context() -> dict[str, object]:
    return cast(dict[str, object], _request()["context"])


def _request() -> dict[str, object]:
    return {
        "url": "https://example.com/",
        "strategy": "google_get",
        "step_budget_s": 12,
        "wait": {"selector": "main", "timeout_s": 3},
        "scroll": True,
        "harvest_xhr": True,
        "context": {
            "proxy_url": "http://proxy.internal:8080",
            "window_size": {"width": 1280, "height": 720},
            "lang": "en-GB",
            "timezone": "Europe/Berlin",
            "block_images": True,
            "cookies": [{"name": "a", "value": "b", "domain": "example.com"}],
            "origin_headers": {"origin": "https://example.com", "headers": {"x": "y"}},
            "tracker_block_patterns": ["*://*.tracker.test/*"],
            "wait_until": "load",
        },
    }


class RenderContractTest(unittest.TestCase):
    def test_paths_are_versioned(self) -> None:
        self.assertEqual(RENDER_PATH, "/v1/render")
        self.assertEqual(HEALTH_PATH, "/healthz")

    def test_request_round_trips(self) -> None:
        request = RenderRequest.model_validate(_request())
        again = RenderRequest.model_validate_json(request.model_dump_json())
        self.assertEqual(request, again)
        self.assertEqual(
            request.context.window_size.width if request.context.window_size else 0,
            1280,
        )

    def test_proxy_url_is_required(self) -> None:
        payload = _request()
        payload["context"] = {
            k: v for k, v in _request_context().items() if k != "proxy_url"
        }
        with self.assertRaises(ValidationError):
            RenderRequest.model_validate(payload)

    def test_missing_context_is_rejected(self) -> None:
        payload = _request()
        del payload["context"]
        with self.assertRaises(ValidationError):
            RenderRequest.model_validate(payload)

    def test_user_agent_is_not_part_of_the_contract(self) -> None:
        payload = _request()
        payload["context"] = {**_request_context(), "user_agent": "x"}
        with self.assertRaises(ValidationError):
            RenderRequest.model_validate(payload)

    def test_unknown_strategy_is_rejected(self) -> None:
        payload = _request()
        payload["strategy"] = "cloudflare_bypass"
        with self.assertRaises(ValidationError):
            RenderRequest.model_validate(payload)

    def test_response_defaults_state_no_bypass_support(self) -> None:
        response = RenderResponse()
        self.assertFalse(response.signals.bypass_supported)
        self.assertFalse(response.signals.bypass_attempted)
        self.assertIsNone(response.error)

    def test_response_round_trips_with_error(self) -> None:
        response = RenderResponse(error=RenderError(kind="overloaded", phase="queue"))
        again = RenderResponse.model_validate_json(response.model_dump_json())
        self.assertEqual(response, again)

    def test_error_kind_is_closed(self) -> None:
        with self.assertRaises(ValidationError):
            RenderError.model_validate({"kind": "weird", "phase": "navigate"})


class RenderContractBoundsTest(unittest.TestCase):
    def test_url_must_be_http_or_https(self) -> None:
        for bad in (
            "file:///etc/passwd",
            "ftp://x/",
            "javascript:alert(1)",
            "about:blank",
            "//x/y",
        ):
            with self.assertRaises(ValidationError, msg=bad):
                RenderRequest.model_validate({**_request(), "url": bad})
        for good in ("http://a.test/", "https://a.test/x?y=1"):
            RenderRequest.model_validate({**_request(), "url": good})

    def test_step_budget_is_capped(self) -> None:
        with self.assertRaises(ValidationError):
            RenderRequest.model_validate(
                {**_request(), "step_budget_s": MAX_STEP_BUDGET_S + 1}
            )
        RenderRequest.model_validate({**_request(), "step_budget_s": MAX_STEP_BUDGET_S})

    def test_health_response_carries_contract_version(self) -> None:
        self.assertEqual(HealthResponse(status="ok").contract_version, CONTRACT_VERSION)
