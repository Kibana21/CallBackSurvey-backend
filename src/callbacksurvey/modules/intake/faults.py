"""Test-only fault injection points for AC-F002-013 (transaction-fault tests).

The hook can be installed only when APP_ENV is `test`; in every other environment `install`
refuses, and `point` is a no-op.
"""

from __future__ import annotations

from collections.abc import Callable

from callbacksurvey.core.config import AppEnv, Settings

POINTS = (
    "after_request",
    "after_case",
    "after_snapshot",
    "after_assignment",
    "after_events",
    "after_decision",
)
_hook: Callable[[str], None] | None = None


class FaultHookRefusedError(RuntimeError):
    pass


def install(settings: Settings, hook: Callable[[str], None] | None) -> None:
    global _hook
    if AppEnv(settings.app_env) is not AppEnv.TEST:
        raise FaultHookRefusedError("fault injection is permitted only when APP_ENV=test")
    _hook = hook


def point(name: str) -> None:
    if _hook is not None:
        _hook(name)
