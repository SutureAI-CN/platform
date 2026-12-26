"""Pure schema definition and strict validator for Scoring Result v1.

Framework-independent module (no FastAPI, SQLAlchemy, or HTTP imports) that enforces
the ``schemaVersion: 1`` contract specified in ``docs/video-scoring-api.md`` §3.
"""

from __future__ import annotations

import copy
import math
from typing import Any

from .dimensions import DIMENSIONS_BY_KEY

VALID_SEVERITIES = frozenset({"normal", "warning", "error"})
VALID_DIMENSION_KEYS = tuple(DIMENSIONS_BY_KEY.keys())
_ALLOWED_DIMENSION_FIELDS = frozenset({"key", "score", "metrics"})


class ScoringContractError(ValueError):
    """Raised when an upstream scoring payload violates the v1 contract."""


SCORING_RESULT_V1_JSON_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://sutureai.local/schemas/scoring-result.v1.json",
    "title": "SutureAI Video Scoring Result (schemaVersion 1)",
    "type": "object",
    "required": [
        "schemaVersion",
        "overallScore",
        "confidence",
        "completed",
        "durationSeconds",
        "dimensions",
        "events",
        "notes",
        "model",
    ],
    "not": {"required": ["narrative"]},
    "properties": {
        "schemaVersion": {"type": "integer", "const": 1},
        "overallScore": {"type": "integer", "minimum": 0, "maximum": 100},
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "completed": {"type": "boolean"},
        "durationSeconds": {"type": "number", "minimum": 0.0},
        "dimensions": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["key", "score"],
                "properties": {
                    "key": {"type": "string", "enum": list(VALID_DIMENSION_KEYS)},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                    "metrics": {
                        "type": "object",
                        "additionalProperties": {"type": "number"},
                    },
                },
                "additionalProperties": False,
            },
        },
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["t", "severity", "code", "label"],
                "properties": {
                    "t": {"type": "number", "minimum": 0.0},
                    "endT": {"type": ["number", "null"], "minimum": 0.0},
                    "severity": {
                        "type": "string",
                        "enum": ["normal", "warning", "error"],
                    },
                    "code": {"type": "string", "minLength": 1},
                    "label": {"type": "string", "minLength": 1, "maxLength": 60},
                    "detail": {"type": "string"},
                    "clip": {"type": "boolean"},
                    "confidence": {
                        "type": ["number", "null"],
                        "minimum": 0.0,
                        "maximum": 1.0,
                    },
                    "impact": {"type": ["number", "null"], "minimum": 0.0},
                    "labelZh": {"type": ["string", "null"]},
                    "detailZh": {"type": ["string", "null"]},
                },
            },
        },
        "notes": {
            "type": "array",
            "items": {"type": "string"},
        },
        "notesZh": {
            "type": ["array", "null"],
            "items": {"type": "string"},
        },
        "model": {
            "type": "object",
            "required": ["name", "version"],
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "version": {"type": "string", "minLength": 1},
            },
        },
        "processingMs": {"type": ["integer", "null"], "minimum": 0},
    },
}


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _require_int_range(value: Any, field: str, lo: int, hi: int | None = None) -> int:
    if not _is_strict_int(value):
        raise ScoringContractError(f"Field '{field}' must be an integer, got {type(value).__name__}.")
    if value < lo or (hi is not None and value > hi):
        bounds = f"[{lo}, {hi}]" if hi is not None else f">= {lo}"
        raise ScoringContractError(f"Field '{field}' must be in {bounds}, got {value}.")
    return value


def _require_number_range(
    value: Any, field: str, lo: float, hi: float | None = None
) -> float:
    if not _is_finite_number(value):
        raise ScoringContractError(
            f"Field '{field}' must be a finite number, got {value!r}."
        )
    num = float(value)
    if num < lo or (hi is not None and num > hi):
        bounds = f"[{lo}, {hi}]" if hi is not None else f">= {lo}"
        raise ScoringContractError(f"Field '{field}' must be in {bounds}, got {num}.")
    return num


def _require_non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScoringContractError(f"Field '{field}' must be a non-empty string.")
    return value


def _validate_dimensions(raw_dims: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_dims, list) or len(raw_dims) == 0:
        raise ScoringContractError("Field 'dimensions' must be a non-empty list.")

    seen_keys: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for idx, dim in enumerate(raw_dims):
        prefix = f"dimensions[{idx}]"
        if not isinstance(dim, dict):
            raise ScoringContractError(f"'{prefix}' must be an object.")

        extra_fields = sorted(set(dim.keys()) - _ALLOWED_DIMENSION_FIELDS)
        if extra_fields:
            raise ScoringContractError(
                f"'{prefix}' contains unexpected field(s): {extra_fields}."
            )

        key = dim.get("key")
        if not isinstance(key, str) or key not in DIMENSIONS_BY_KEY:
            raise ScoringContractError(
                f"'{prefix}.key' must be one of {list(VALID_DIMENSION_KEYS)}, got {key!r}."
            )
        if key in seen_keys:
            raise ScoringContractError(f"Duplicate dimension key: {key!r}.")
        seen_keys.add(key)

        score = _require_int_range(dim.get("score"), f"{prefix}.score", 0, 100)
        entry: dict[str, Any] = {"key": key, "score": score}

        if "metrics" in dim:
            metrics = dim["metrics"]
            if not isinstance(metrics, dict):
                raise ScoringContractError(f"'{prefix}.metrics' must be an object.")
            clean_metrics: dict[str, int | float] = {}
            for m_key, m_val in metrics.items():
                if not isinstance(m_key, str) or not m_key.strip():
                    raise ScoringContractError(
                        f"'{prefix}.metrics' keys must be non-empty strings."
                    )
                if not _is_finite_number(m_val):
                    raise ScoringContractError(
                        f"'{prefix}.metrics.{m_key}' must be a finite number, got {m_val!r}."
                    )
                clean_metrics[m_key] = m_val
            entry["metrics"] = clean_metrics

        cleaned.append(entry)

    return cleaned


def _validate_events(raw_events: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_events, list):
        raise ScoringContractError("Field 'events' must be a list.")

    prev_t: float | None = None
    cleaned: list[dict[str, Any]] = []
    for idx, ev in enumerate(raw_events):
        prefix = f"events[{idx}]"
        if not isinstance(ev, dict):
            raise ScoringContractError(f"'{prefix}' must be an object.")

        t_val = _require_number_range(ev.get("t"), f"{prefix}.t", 0.0)
        if prev_t is not None and t_val < prev_t:
            raise ScoringContractError(
                f"'{prefix}.t' ({t_val}) is less than previous event t ({prev_t}); "
                "events must be sorted in ascending order by 't'."
            )
        prev_t = t_val

        severity = ev.get("severity")
        if not isinstance(severity, str) or severity not in VALID_SEVERITIES:
            raise ScoringContractError(
                f"'{prefix}.severity' must be one of {sorted(VALID_SEVERITIES)}, got {severity!r}."
            )

        code = _require_non_empty_str(ev.get("code"), f"{prefix}.code")

        label = ev.get("label")
        if not isinstance(label, str) or not label.strip() or not (1 <= len(label) <= 60):
            raise ScoringContractError(
                f"'{prefix}.label' must be a non-empty string with length 1..60."
            )

        if "detail" in ev:
            detail = ev["detail"]
            if not isinstance(detail, str):
                raise ScoringContractError(f"'{prefix}.detail' must be a string.")
        else:
            detail = ""

        if "clip" in ev:
            clip = ev["clip"]
            if not isinstance(clip, bool):
                raise ScoringContractError(f"'{prefix}.clip' must be a boolean.")
        else:
            clip = False

        entry: dict[str, Any] = {
            "t": t_val,
            "severity": severity,
            "code": code,
            "label": label,
            "detail": detail,
            "clip": clip,
        }

        if "endT" in ev and ev["endT"] is not None:
            end_t = _require_number_range(ev["endT"], f"{prefix}.endT", 0.0)
            if end_t < t_val:
                raise ScoringContractError(
                    f"'{prefix}.endT' ({end_t}) must be >= '{prefix}.t' ({t_val})."
                )
            entry["endT"] = end_t

        if "confidence" in ev and ev["confidence"] is not None:
            entry["confidence"] = _require_number_range(
                ev["confidence"], f"{prefix}.confidence", 0.0, 1.0
            )

        if "impact" in ev and ev["impact"] is not None:
            entry["impact"] = _require_number_range(ev["impact"], f"{prefix}.impact", 0.0)

        for zh_field in ("labelZh", "detailZh"):
            if zh_field in ev and ev[zh_field] is not None:
                val = ev[zh_field]
                if not isinstance(val, str):
                    raise ScoringContractError(
                        f"'{prefix}.{zh_field}' must be a string or null."
                    )
                entry[zh_field] = val

        cleaned.append(entry)

    return cleaned


def validate_scoring_result_v1(
    payload: Any, *, allow_narrative: bool = False
) -> dict[str, Any]:
    """Validate an upstream scoring result against schemaVersion 1 and return a clean copy."""
    if not isinstance(payload, dict):
        raise ScoringContractError(
            f"Scoring result payload must be an object, got {type(payload).__name__}."
        )

    if "narrative" in payload and not allow_narrative:
        raise ScoringContractError(
            "Scoring result must not include 'narrative' (reserved for local demo annotations)."
        )

    schema_version = payload.get("schemaVersion")
    if not _is_strict_int(schema_version) or schema_version != 1:
        raise ScoringContractError(
            f"Field 'schemaVersion' must be integer 1, got {schema_version!r}."
        )

    overall_score = _require_int_range(payload.get("overallScore"), "overallScore", 0, 100)
    confidence = _require_number_range(payload.get("confidence"), "confidence", 0.0, 1.0)

    completed = payload.get("completed")
    if not isinstance(completed, bool):
        raise ScoringContractError("Field 'completed' must be a boolean.")

    duration_seconds = _require_number_range(
        payload.get("durationSeconds"), "durationSeconds", 0.0
    )
    dimensions = _validate_dimensions(payload.get("dimensions"))
    events = _validate_events(payload.get("events"))

    notes = payload.get("notes")
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        raise ScoringContractError("Field 'notes' must be a list of strings.")

    model = payload.get("model")
    if not isinstance(model, dict):
        raise ScoringContractError("Field 'model' must be an object.")
    model_name = _require_non_empty_str(model.get("name"), "model.name")
    model_version = _require_non_empty_str(model.get("version"), "model.version")
    clean_model = copy.deepcopy(model)
    clean_model["name"] = model_name
    clean_model["version"] = model_version

    result: dict[str, Any] = {
        "schemaVersion": 1,
        "overallScore": overall_score,
        "confidence": confidence,
        "completed": completed,
        "durationSeconds": duration_seconds,
        "dimensions": dimensions,
        "events": events,
        "notes": list(notes),
        "model": clean_model,
    }

    if "processingMs" in payload and payload["processingMs"] is not None:
        result["processingMs"] = _require_int_range(
            payload["processingMs"], "processingMs", 0
        )

    if "notesZh" in payload and payload["notesZh"] is not None:
        notes_zh = payload["notesZh"]
        if not isinstance(notes_zh, list) or not all(isinstance(n, str) for n in notes_zh):
            raise ScoringContractError("Field 'notesZh' must be a list of strings.")
        result["notesZh"] = list(notes_zh)

    if allow_narrative and "narrative" in payload and payload["narrative"] is not None:
        if not isinstance(payload["narrative"], dict):
            raise ScoringContractError("Field 'narrative' must be an object.")
        result["narrative"] = copy.deepcopy(payload["narrative"])

    return result
