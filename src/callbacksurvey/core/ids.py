"""Opaque identifier factory (injectable for deterministic tests)."""

from __future__ import annotations

import uuid
from typing import Protocol


class IdFactory(Protocol):
    def new(self) -> uuid.UUID: ...


class RandomIds:
    def new(self) -> uuid.UUID:
        return uuid.uuid4()


class SequentialIds:
    def __init__(self, seed: int = 1) -> None:
        self._n = seed

    def new(self) -> uuid.UUID:
        value = uuid.UUID(int=self._n, version=4)
        self._n += 1
        return value
