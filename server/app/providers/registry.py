"""Generic provider registry for decoupled scoring and report backends."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from ..config import Settings

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """Declarative metadata describing a registered pipeline provider."""

    key: str
    description: str = ""
    required_settings: tuple[str, ...] = ()


class ProviderRegistry(Generic[T]):
    """Registry mapping normalized provider keys to Settings-driven factories and specs."""

    def __init__(self, kind: str = "provider") -> None:
        self._kind = kind
        self._factories: dict[str, Callable[[Settings], T]] = {}
        self._specs: dict[str, ProviderSpec] = {}

    @staticmethod
    def _normalize(key: str) -> str:
        return key.strip().lower()

    def register(
        self,
        key: str,
        factory: Callable[[Settings], T],
        *,
        description: str = "",
        required_settings: tuple[str, ...] = (),
    ) -> ProviderSpec:
        normalized = self._normalize(key)
        if not normalized:
            raise ValueError(f"{self._kind.capitalize()} key must not be empty.")
        spec = ProviderSpec(
            key=normalized,
            description=description.strip(),
            required_settings=tuple(required_settings),
        )
        self._factories[normalized] = factory
        self._specs[normalized] = spec
        return spec

    def get_spec(self, key: str) -> ProviderSpec:
        normalized = self._normalize(key)
        spec = self._specs.get(normalized)
        if spec is None:
            registered = ", ".join(self.list_keys()) or "(none)"
            raise ValueError(
                f"Unknown {self._kind}: {key!r}. Registered keys: {registered}"
            )
        return spec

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

    def describe(self) -> list[ProviderSpec]:
        return [self._specs[key] for key in self.list_keys()]

    def validate_settings(self, key: str, settings: Settings) -> list[str]:
        """Validate required Settings attributes for the given provider key."""
        spec = self.get_spec(key)
        errors: list[str] = []
        for attr in spec.required_settings:
            value = getattr(settings, attr, None)
            if value is None or (isinstance(value, str) and not value.strip()):
                errors.append(
                    f"{self._kind} '{spec.key}' requires non-empty setting '{attr}'."
                )
        return errors
