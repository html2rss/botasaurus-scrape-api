"""Sidecar settings, read once from the environment."""

import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Settings:
    # Control port: non-loopback so the API container can reach it on the internal network.
    host: str = "0.0.0.0"
    port: int = 8080
    max_concurrency: int = 2
    restart_after_renders: int = 100
    # The browser's own (non-context) traffic goes here; nothing listens, so it goes nowhere.
    deny_proxy_url: str = "http://127.0.0.1:9"
    bypass_settle_s: float = 4.0
    # Wall-clock allowance beyond step_budget_s for the whole render, and for closing a context.
    grace_s: float = 5.0
    close_timeout_s: float = 5.0

    @classmethod
    def from_env(cls) -> Settings:
        d = cls()
        return cls(
            host=os.environ.get("SIDECAR_HOST", d.host),
            port=int(os.environ.get("SIDECAR_PORT", d.port)),
            max_concurrency=int(
                os.environ.get("SIDECAR_MAX_CONCURRENCY", d.max_concurrency)
            ),
            restart_after_renders=int(
                os.environ.get("SIDECAR_RESTART_AFTER", d.restart_after_renders)
            ),
            deny_proxy_url=os.environ.get("SIDECAR_DENY_PROXY_URL", d.deny_proxy_url),
            bypass_settle_s=float(
                os.environ.get("SIDECAR_BYPASS_SETTLE_S", d.bypass_settle_s)
            ),
        )
