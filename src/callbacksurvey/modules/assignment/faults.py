"""Test-only fault point for the evaluator (AC-F005-039). Installable only when APP_ENV is
`test`; in every other environment `install` refuses and `point` does nothing."""

from __future__ import annotations

from collections.abc import Callable

from callbacksurvey.core.config import AppEnv, Settings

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
