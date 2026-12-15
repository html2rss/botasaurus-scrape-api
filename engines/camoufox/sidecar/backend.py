"""The seam between the HTTP app and the browser engine."""

from typing import Protocol

from render_contract import RenderRequest, RenderResponse


class BrowserBackend(Protocol):
    """Owns all browser state on the loop that calls it.

    `render` returns a RenderResponse; timeouts, navigation failures and crashes are
    reported in `response.error`, never raised.
    """

    async def start(self) -> None: ...

    async def render(self, request: RenderRequest) -> RenderResponse: ...

    async def close(self) -> None: ...

    def is_healthy(self) -> bool:
        """False while the browser is disconnected or restarting."""
        ...
