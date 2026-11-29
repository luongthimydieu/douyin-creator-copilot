from __future__ import annotations

from .base import AuthError, GenRequest, GenStatus, GenTask, Provider, ProviderError
from .hailuo import HailuoProvider
from .kling import KlingProvider
from .mock import MockProvider
from .seedance import SeedanceProvider
from .vidu import ViduProvider

PROVIDERS: dict[str, type[Provider]] = {
    provider.key: provider
    for provider in (SeedanceProvider, KlingProvider, HailuoProvider, ViduProvider, MockProvider)
}

BASE_URL_ENV = {
    "seedance": "ARK_BASE_URL",
    "kling": "KLING_BASE_URL",
    "hailuo": "MINIMAX_BASE_URL",
    "vidu": "VIDU_BASE_URL",
}


def create(key: str, env: dict[str, str] | None = None) -> Provider:
    import os

    if key not in PROVIDERS:
        raise ValueError(f"unknown provider: {key}; choose from {', '.join(PROVIDERS)}")
    env = dict(env if env is not None else os.environ)
    provider = PROVIDERS[key]
    credentials = {name: env.get(name, "") for name in provider.env_vars}
    base_url = env.get(BASE_URL_ENV.get(key, ""), "")
    return provider(credentials, base_url=base_url or None)


__all__ = [
    "PROVIDERS",
    "BASE_URL_ENV",
    "AuthError",
    "GenRequest",
    "GenStatus",
    "GenTask",
    "Provider",
    "ProviderError",
    "create",
]
