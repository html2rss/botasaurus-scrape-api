"""Entrypoint: `python -m sidecar.main`."""

import uvicorn

from sidecar.app import create_app
from sidecar.camoufox_backend import CamoufoxBackend
from sidecar.settings import Settings


def main() -> None:
    settings = Settings.from_env()
    uvicorn.run(
        create_app(CamoufoxBackend(settings), settings),
        host=settings.host,
        port=settings.port,
    )


if __name__ == "__main__":
    main()
