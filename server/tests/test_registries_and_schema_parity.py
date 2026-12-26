"""Unit tests for ProviderRegistry specs, RouterRegistry, and v1 schema parity."""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi import APIRouter

from app.config import Settings
from app.main import create_app
from app.providers import default_report_registry, default_scoring_registry
from app.providers.scoring_contract import (
    SCORING_RESULT_V1_JSON_SCHEMA,
    validate_scoring_result_v1,
)
from app.routers.registry import RouterRegistry, default_router_registry


def test_provider_registries_expose_specs_and_validate_settings(settings: Settings) -> None:
    scoring_specs = {spec.key: spec for spec in default_scoring_registry.describe()}
    assert set(scoring_specs) == {"demo", "http", "mock"}
    assert scoring_specs["http"].required_settings == ("scoring_url",)
    assert all(spec.description for spec in scoring_specs.values())

    report_specs = {spec.key: spec for spec in default_report_registry.describe()}
    assert set(report_specs) == {"template"}
    assert report_specs["template"].description

    assert default_scoring_registry.validate_settings("http", settings) == []
    bad_settings = replace(settings, scoring_url="   ")
    errs = default_scoring_registry.validate_settings("http", bad_settings)
    assert len(errs) == 1 and "scoring_url" in errs[0]


def test_router_registry_mounts_all_modules_and_rejects_duplicates(settings: Settings) -> None:
    app = create_app(settings, auto_seed=False)
    assert app.state.mounted_routers == [
        "auth",
        "tasks",
        "sessions",
        "reports",
        "dashboard",
        "instructor",
    ]
    assert len(default_router_registry.describe()) == 6

    reg = RouterRegistry()
    reg.register("alpha", APIRouter())
    with pytest.raises(ValueError, match="Duplicate router key"):
        reg.register("ALPHA", APIRouter())
    with pytest.raises(ValueError, match="must not be empty"):
        reg.register("  ", APIRouter())


def test_scoring_result_v1_schema_declares_notes_zh_and_validates_bilingual_payload() -> None:
    props = SCORING_RESULT_V1_JSON_SCHEMA["properties"]
    assert "notesZh" in props
    assert "processingMs" in props

    payload = {
        "schemaVersion": 1,
        "overallScore": 72,
        "confidence": 0.75,
        "completed": False,
        "durationSeconds": 118.2,
        "dimensions": [{"key": "efficiency", "score": 74, "metrics": {"idleRatio": 0.14}}],
        "events": [
            {
                "t": 12.0,
                "endT": 18.5,
                "severity": "warning",
                "code": "insertion_retry",
                "label": "Repeated needle insertion attempt",
                "labelZh": "重复进针尝试",
                "clip": True,
                "confidence": 0.84,
                "impact": 3.5,
            }
        ],
        "notes": ["Recording ended before completion."],
        "notesZh": ["录像在完成前结束。"],
        "model": {"name": "vlm_events", "version": "0.2.0"},
        "processingMs": 14820,
    }
    cleaned = validate_scoring_result_v1(payload)
    assert cleaned["notesZh"] == ["录像在完成前结束。"]
    assert cleaned["processingMs"] == 14820
