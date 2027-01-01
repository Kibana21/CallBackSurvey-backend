"""Access to the authoritative specs repository (CALLBACKSURVEY_SPECS_PATH)."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

BACKEND_ROOT = Path(__file__).resolve().parents[2]


def specs_root() -> Path:
    raw = os.environ.get("CALLBACKSURVEY_SPECS_PATH", "../CallBackSurvey-specs")
    p = (BACKEND_ROOT / raw).resolve() if not Path(raw).is_absolute() else Path(raw)
    if not (p / "04-contracts" / "openapi.yaml").exists():
        raise FileNotFoundError("CALLBACKSURVEY_SPECS_PATH does not point at CallBackSurvey-specs")
    return p


@lru_cache(maxsize=1)
def openapi() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((specs_root() / "04-contracts/openapi.yaml").read_text())
    return data


def cp01_operations() -> list[tuple[str, str, dict[str, Any]]]:
    ops = []
    for path, item in openapi()["paths"].items():
        for method, op in item.items():
            if (
                method in {"get", "post", "put", "patch", "delete"}
                and op.get("x-checkpoint") == "CP-01"
            ):
                ops.append((method.upper(), path, op))
    return ops


def operations(*checkpoints: str) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method.upper(), path, op)
        for path, item in openapi()["paths"].items()
        for method, op in item.items()
        if method in {"get", "post", "put", "patch", "delete"}
        and op.get("x-checkpoint") in checkpoints
    ]


def staff_operations() -> list[tuple[str, str, dict[str, Any]]]:
    return [o for o in cp01_operations() if any("StaffOIDC" in s for s in o[2].get("security", []))]


def concrete_path(path: str) -> str:
    return path.replace("{assignment_id}", "00000000-0000-4000-8000-000000000001")
