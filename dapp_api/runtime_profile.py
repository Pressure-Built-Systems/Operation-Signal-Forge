"""Runtime profile for DApp auth surfaces.

Profiles:
  engineering (default) — fixture holder, server dev sign, mock password allowed
  production            — presentation-only; no mock password; no fixture/dev sign

Override with SF_RUNTIME_PROFILE=engineering|production
Individual flags still work when set explicitly:
  SF_ALLOW_MOCK_PASSWORD
  SF_ALLOW_DEV_HOLDER
"""

from __future__ import annotations

import os
from typing import Any


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def get_profile_name() -> str:
    name = (os.environ.get("SF_RUNTIME_PROFILE") or "engineering").strip().lower()
    if name in {"prod", "production"}:
        return "production"
    return "engineering"


def is_production() -> bool:
    return get_profile_name() == "production"


def allow_mock_password() -> bool:
    # Explicit env wins; else production=off, engineering=on
    if os.environ.get("SF_ALLOW_MOCK_PASSWORD") is not None:
        return _env_bool("SF_ALLOW_MOCK_PASSWORD", False)
    return not is_production()


def allow_dev_holder() -> bool:
    """Fixture / server-side PEM holder paths."""
    if os.environ.get("SF_ALLOW_DEV_HOLDER") is not None:
        return _env_bool("SF_ALLOW_DEV_HOLDER", False)
    return not is_production()


def public_auth_config() -> dict[str, Any]:
    """Safe-to-expose flags for the SPA (no secrets)."""
    return {
        "profile": get_profile_name(),
        "allow_mock_password": allow_mock_password(),
        "allow_dev_holder": allow_dev_holder(),
        "presentation_required": True,
        "note": (
            "Proof establishes identity context only; "
            "Authorization Matrix remains sole operational authorizer."
        ),
    }
