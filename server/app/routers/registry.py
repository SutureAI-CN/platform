"""Declarative FastAPI router registry for SutureAI platform backend modules."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, FastAPI

from . import auth, dashboard, instructor, reports, sessions, tasks


@dataclass(frozen=True, slots=True)
class RouterSpec:
    """Metadata describing a mounted API router module."""

    key: str
    router: APIRouter
    description: str = ""


class RouterRegistry:
    """Ordered registry preventing duplicate router keys and centralizing FastAPI mounting."""

    def __init__(self) -> None:
        self._specs: dict[str, RouterSpec] = {}
        self._order: list[str] = []

    @staticmethod
    def _normalize(key: str) -> str:
        return key.strip().lower()

    def register(
        self,
        key: str,
        router: APIRouter,
        *,
        description: str = "",
    ) -> RouterSpec:
        normalized = self._normalize(key)
        if not normalized:
            raise ValueError("Router key must not be empty.")
        if normalized in self._specs:
            raise ValueError(f"Duplicate router key: {normalized!r}.")
        spec = RouterSpec(key=normalized, router=router, description=description.strip())
        self._specs[normalized] = spec
        self._order.append(normalized)
        return spec

    def list_keys(self) -> list[str]:
        return list(self._order)

    def describe(self) -> list[RouterSpec]:
        return [self._specs[key] for key in self._order]

    def mount_all(self, app: FastAPI) -> list[str]:
        mounted: list[str] = []
        for spec in self.describe():
            app.include_router(spec.router)
            mounted.append(spec.key)
        return mounted


def build_default_router_registry() -> RouterRegistry:
    registry = RouterRegistry()
    registry.register("auth", auth.router, description="Authentication and session cookies")
    registry.register("tasks", tasks.router, description="Training task catalog")
    registry.register("sessions", sessions.router, description="Training session upload & status")
    registry.register("reports", reports.router, description="Training reports, feedback & appeals")
    registry.register("dashboard", dashboard.router, description="Student dashboard summaries")
    registry.register("instructor", instructor.router, description="Instructor cohort & review workflows")
    return registry


default_router_registry = build_default_router_registry()
ROUTER_REGISTRY: dict[str, APIRouter] = {
    spec.key: spec.router for spec in default_router_registry.describe()
}
