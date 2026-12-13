from collections.abc import Generator
from enum import Enum
from typing import Any

from botasaurus_driver.cdp.network import Request

class RequestId(str): ...

class RequestStage(Enum):
    REQUEST = "Request"
    RESPONSE = "Response"

class RequestPattern:
    def __init__(
        self,
        *,
        url_pattern: str | None = ...,
        request_stage: RequestStage | None = ...,
    ) -> None: ...

class HeaderEntry:
    name: str
    value: str

    def __init__(self, *, name: str, value: str) -> None: ...

class RequestPaused:
    request_id: RequestId
    request: Request

    @classmethod
    def from_json(cls, json: dict[str, Any]) -> RequestPaused: ...

def enable(
    patterns: list[RequestPattern] | None = ...,
) -> Generator[dict[str, Any], dict[str, Any]]: ...
def continue_request(
    request_id: RequestId,
    *,
    headers: list[HeaderEntry] | None = ...,
) -> Generator[dict[str, Any], dict[str, Any]]: ...
