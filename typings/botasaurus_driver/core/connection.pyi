from typing import Any

class Connection:
    websocket: Any
    queue: Any
    @property
    def target(self) -> Any: ...
