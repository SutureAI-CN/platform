"""Provider registry and built-in scoring/report provider factories.

Select providers via environment variables:
- ``SUTURE_SCORING_PROVIDER``: ``demo`` (default: registered demo videos get their
  annotation, everything else falls back via ``SUTURE_DEMO_FALLBACK``), ``mock``, or ``http``.
- ``SUTURE_DEMO_FALLBACK``: ``mock`` (default), ``http``, or ``reject``.
- ``SUTURE_REPORT_PROVIDER``: ``template`` (default).
"""

from __future__ import annotations

from ..config import Settings
from .base import ReportProvider, ScoringProvider
from .demo import DemoScoringProvider
from .http_scoring import HttpScoringProvider, ScoringApiClient
from .mock_scoring import MockScoringProvider
from .registry import ProviderRegistry, ProviderSpec
from .template_report import TemplateReportProvider

default_scoring_registry: ProviderRegistry[ScoringProvider] = ProviderRegistry(
    "scoring provider"
)
default_report_registry: ProviderRegistry[ReportProvider] = ProviderRegistry(
    "report provider"
)


def _build_mock_scoring_provider(settings: Settings) -> ScoringProvider:
    return MockScoringProvider(delay_s=settings.mock_scoring_delay_s)


def _build_http_scoring_provider(settings: Settings) -> ScoringProvider:
    client = ScoringApiClient(
        base_url=settings.scoring_url,
        api_key=settings.scoring_api_key,
        request_timeout_s=settings.scoring_request_timeout_s,
    )
    return HttpScoringProvider(
        client,
        timeout_s=settings.scoring_timeout_s,
        poll_interval_s=settings.scoring_poll_interval_s,
    )


def _build_demo_scoring_provider(settings: Settings) -> ScoringProvider:
    fallback_key = settings.demo_fallback.strip().lower()
    if fallback_key == "demo":
        raise ValueError("Demo scoring provider cannot use 'demo' as its own fallback.")
    if fallback_key == "reject":
        fallback: ScoringProvider | None = None
    elif fallback_key in default_scoring_registry.list_keys():
        fallback = default_scoring_registry.build(fallback_key, settings)
    else:
        supported = ", ".join(
            [*(k for k in default_scoring_registry.list_keys() if k != "demo"), "reject"]
        )
        raise ValueError(
            f"Unknown demo fallback: {settings.demo_fallback!r}. "
            f"Supported values: {supported}."
        )
    return DemoScoringProvider(
        settings.demo_dir,
        settings.demo_analysis_s,
        fallback=fallback,
    )


def _build_template_report_provider(settings: Settings) -> ReportProvider:
    return TemplateReportProvider(delay_s=settings.mock_report_delay_s)


default_scoring_registry.register(
    "mock",
    _build_mock_scoring_provider,
    description="Deterministic offline mock scoring provider for local development and tests.",
)
default_scoring_registry.register(
    "http",
    _build_http_scoring_provider,
    description="Asynchronous HTTP JSON v1 adapter targeting the external SutureAI scoring service.",
    required_settings=("scoring_url",),
)
default_scoring_registry.register(
    "demo",
    _build_demo_scoring_provider,
    description="Registered demo-recording matcher with configurable fallback provider.",
    required_settings=("demo_dir",),
)
default_report_registry.register(
    "template",
    _build_template_report_provider,
    description="Deterministic bilingual template-based training report generator.",
)


def build_scoring_provider(settings: Settings) -> ScoringProvider:
    return default_scoring_registry.build(settings.scoring_provider, settings)


def build_report_provider(settings: Settings) -> ReportProvider:
    return default_report_registry.build(settings.report_provider, settings)


__all__ = [
    "ProviderRegistry",
    "ProviderSpec",
    "build_report_provider",
    "build_scoring_provider",
    "default_report_registry",
    "default_scoring_registry",
]
