"""Generic provider registry for decoupled scoring and report backends."""

from __future__ import annotations

from collections.abc import Callable
from typing import Generic, TypeVar

from ..config import Settings

T = TypeVar("T")


class ProviderRegistry(Generic[T]):
    """Registry mapping normalized provider keys to Settings-driven factories."""

    def __init__(self, kind: str = "provider") -> None:
        self._kind = kind
        self._factories: dict[str, Callable[[Settings], T]] = {}

    @staticmethod
    def _normalize(key: str) -> str:
        return key.strip().lower()

    def register(self, key: str, factory: Callable[[Settings], T]) -> None:
        normalized = self._normalize(key)
        if not normalized:
            raise ValueError(f"{self._kind.capitalize()} key must not be empty.")
        self._factories[normalized] = factory

    def build(self, key: str, settings: Settings) -> T:
        normalized = self._normalize(key)
        factory = self._factories.get(normalized)
        if factory is None:
            registered = ", ".join(self.list_keys()) or "(none)"
            raise ValueError(
                f"Unknown {self._kind}: {key!r}. Registered keys: {registered}"
            )
        return factory(settings)

    def list_keys(self) -> list[str]:
        return sorted(self._factories.keys())
