from collections.abc import Generator
from typing import Any

def set_timezone_override(
    timezone_id: str,
) -> Generator[dict[str, Any], dict[str, Any]]: ...
