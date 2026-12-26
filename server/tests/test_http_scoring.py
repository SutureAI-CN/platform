from __future__ import annotations

import copy
import hashlib
from dataclasses import replace
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import TrainingSession
from app.providers import (
    ProviderRegistry,
    build_report_provider,
    build_scoring_provider,
    default_scoring_registry,
)
from app.providers.base import ScoringContext, UserFacingError
from app.providers.demo import DemoScoringProvider
from app.providers.http_scoring import (
    HttpScoringProvider,
    ScoringApiClient,
    ScoringServiceError,
)
from app.providers.scoring_contract import (
    SCORING_RESULT_V1_JSON_SCHEMA,
    ScoringContractError,
    validate_scoring_result_v1,
)
from tests.conftest import login
from tests.test_api import FAKE_MP4, new_session, upload


class FakeClock:
    """Deterministic fake monotonic clock and sleep pair for 0ms offline tests."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _parse_multipart(request: httpx.Request) -> tuple[dict[str, str], dict[str, tuple[str | None, bytes]]]:
    """Parse multipart/form-data request body using stdlib email parser."""
    content_type = request.headers["content-type"]
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + request.content
    msg = BytesParser(policy=email_policy).parsebytes(raw_msg)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str | None, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_param("filename", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files[name] = (filename, payload)
        else:
            fields[name] = payload.decode("utf-8")
    return fields, files


def _valid_v1_result(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schemaVersion": 1,
        "overallScore": 78,
        "confidence": 0.84,
        "completed": True,
        "durationSeconds": 95.5,
        "dimensions": [
            {"key": "efficiency", "score": 80, "metrics": {"idleRatio": 0.10, "pathLengthCm": 210}},
            {"key": "accuracy", "score": 76, "metrics": {"entryDeviationMm": 1.4, "insertionAttempts": 1}},
            {"key": "procedural_flow", "score": 82, "metrics": {"stepsCompleted": 7, "stepsTotal": 7, "reworkCount": 0}},
            {"key": "safety", "score": 84, "metrics": {"needleDrops": 0, "wrongToolEvents": 0}},
            {"key": "product_quality", "score": 68, "metrics": {"knotThrows": 3}},
        ],
        "events": [
            {
                "t": 2.0,
                "severity": "normal",
                "code": "task_start",
                "label": "Task started",
                "detail": "Hands entered the practice area.",
                "clip": False,
                "labelZh": "任务开始",
                "detailZh": "双手进入操作区。",
            },
            {
                "t": 34.5,
                "endT": 38.0,
                "severity": "warning",
                "code": "suture_twist",
                "label": "Thread twisted during pull",
                "detail": "Excessive twist appeared while tightening the loop.",
                "clip": True,
                "confidence": 0.88,
                "impact": 11,
                "labelZh": "拉线时缝线打绞",
                "detailZh": "收紧线环时缝线发生明显扭转，影响打结平整度。",
            },
            {
                "t": 90.0,
                "severity": "normal",
                "code": "task_complete",
                "label": "Task completed",
                "detail": "Final throw completed cleanly.",
                "clip": True,
                "labelZh": "任务完成",
                "detailZh": "最后一结完成。",
            },
        ],
        "notes": ["Minor glare on the needle holder near 0:35."],
        "model": {"name": "suture-scorer", "version": "1.2.0"},
        "processingMs": 18420,
    }
    base.update(overrides)
    return base


def _make_video_file(tmp_path: Path, name: str = "practice.mp4", data: bytes = FAKE_MP4) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------------------
# 1. End-to-end Pipeline run with HttpScoringProvider + EN/ZH reports
# ---------------------------------------------------------------------------


def test_e2e_pipeline_http_scoring_and_bilingual_report(settings: Settings):
    clock = FakeClock()
    seen_requests: list[httpx.Request] = []
    submitted: dict[str, Any] = {}
    poll_count = 0
    result_payload = _valid_v1_result()

    poll_responses = [
        {"status": "queued", "progress": 0.0, "stage": None},
        {"status": "running", "progress": 0.35, "stage": "detect_instruments"},
        {"status": "running", "progress": 0.62, "stage": "track_hands"},
        # Regressing progress and out-of-order stage must be clamped/ignored
        {"status": "running", "progress": 0.20, "stage": "verify"},
        {"status": "running", "progress": 0.85, "stage": "score_dimensions"},
        {
            "status": "succeeded",
            "progress": 1.0,
            "stage": "score_dimensions",
            "result": result_payload,
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        seen_requests.append(request)
        assert request.headers.get("authorization") == "Bearer test-secret-token"
        if request.method == "POST" and request.url.path == "/v1/jobs":
            fields, files = _parse_multipart(request)
            submitted["fields"] = fields
            submitted["files"] = files
            return httpx.Response(
                202,
                json={"jobId": fields["jobId"], "status": "queued"},
            )
        if request.method == "GET" and request.url.path.startswith("/v1/jobs/"):
            body = poll_responses[min(poll_count, len(poll_responses) - 1)]
            poll_count += 1
            return httpx.Response(200, json=body)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    api_client = ScoringApiClient(
        "http://scoring.test:9000",
        api_key="test-secret-token",
        transport=transport,
    )
    http_provider = HttpScoringProvider(
        api_client,
        timeout_s=60.0,
        poll_interval_s=1.0,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )

    recorded_progress: list[tuple[float, str]] = []
    original_score = http_provider.score

    def spy_score(ctx: ScoringContext) -> dict[str, Any]:
        orig_cb = ctx.progress

        def wrapped_progress(fraction: float, stage: str) -> None:
            recorded_progress.append((fraction, stage))
            orig_cb(fraction, stage)

        return original_score(replace(ctx, progress=wrapped_progress))

    http_provider.score = spy_score  # type: ignore[method-assign]

    app = create_app(replace(settings, scoring_provider="mock"))
    app.state.pipeline.scoring = http_provider

    with TestClient(app) as client:
        login(client)
        session = new_session(client, task_id="simple-suturing")
        assert upload(client, session["id"], data=FAKE_MP4, name="attempt1.mp4").status_code == 200

        app.state.pipeline.run_until_idle()

        # Verify multipart submission payload
        expected_sha = hashlib.sha256(FAKE_MP4).hexdigest()
        assert submitted["fields"]["jobId"] == session["id"]
        assert submitted["fields"]["taskId"] == "simple-suturing"
        assert float(submitted["fields"]["durationSeconds"]) == 95.5
        assert submitted["fields"]["sha256"] == expected_sha
        assert submitted["files"]["video"] == ("attempt1.mp4", FAKE_MP4)

        # Verify monotonic progress and non-regressing stages
        assert recorded_progress == [
            (0.0, "verify"),
            (0.35, "detect_instruments"),
            (0.62, "track_hands"),
            (0.62, "track_hands"),  # guarded against regression to (0.20, "verify")
            (0.85, "score_dimensions"),
            (1.0, "score_dimensions"),
        ]
        assert clock.sleeps == [1.0, 1.0, 1.0, 1.0, 1.0]

        done = client.get(f"/api/sessions/{session['id']}").json()
        assert done["status"] == "ready"
        assert done["overallScore"] == 78

        with app.state.db.session() as db:
            raw = db.get(TrainingSession, session["id"]).scoring.raw
            assert raw["source"] == "http:suture-scorer@1.2.0"

        # Verify English and Chinese report rendering
        en = client.get(f"/api/reports/{session['id']}", headers={"Accept-Language": "en-US"}).json()
        zh = client.get(f"/api/reports/{session['id']}", headers={"Accept-Language": "zh-CN"}).json()

        assert en["focus"]["code"] == "suture_twist"
        assert en["focus"]["title"] == "Thread twisted during pull"
        assert en["focus"]["why"] == "Excessive twist appeared while tightening the loop."
        assert "Minor glare on the needle holder near 0:35." in en["uncertainty"]

        assert zh["focus"]["code"] == "suture_twist"
        assert zh["focus"]["title"] == "拉线时缝线打绞"
        assert zh["focus"]["why"] == "收紧线环时缝线发生明显扭转，影响打结平整度。"
        assert zh["timeline"][1]["title"] == "拉线时缝线打绞"
        assert zh["timeline"][1]["detail"] == "收紧线环时缝线发生明显扭转，影响打结平整度。"
        assert "Minor glare on the needle holder near 0:35." in zh["uncertainty"]


# ---------------------------------------------------------------------------
# 2. DemoScoringProvider with demo_fallback="http"
# ---------------------------------------------------------------------------


def test_demo_provider_with_http_fallback(settings: Settings):
    clock = FakeClock()
    http_calls: list[tuple[str, str]] = []
    result_payload = _valid_v1_result(overallScore=83)

    def handler(request: httpx.Request) -> httpx.Response:
        http_calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/jobs":
            return httpx.Response(202, json={"jobId": "x", "status": "queued"})
        if request.method == "GET" and request.url.path.startswith("/v1/jobs/"):
            return httpx.Response(
                200,
                json={"status": "succeeded", "progress": 1.0, "stage": "score_dimensions", "result": result_payload},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    http_provider = HttpScoringProvider(
        api_client,
        timeout_s=30.0,
        poll_interval_s=0.5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )

    app = create_app(replace(settings, scoring_provider="demo", demo_fallback="http"))
    assert isinstance(app.state.pipeline.scoring, DemoScoringProvider)
    assert isinstance(app.state.pipeline.scoring.fallback, HttpScoringProvider)
    app.state.pipeline.scoring.fallback = http_provider

    with TestClient(app) as client:
        login(client)

        # Registered golden demo video -> local annotation, 0 HTTP calls
        s_demo = new_session(client)
        assert upload(client, s_demo["id"], name="suture_1.mp4").status_code == 200
        app.state.pipeline.run_until_idle()
        assert http_calls == []
        assert client.get(f"/api/reports/{s_demo['id']}").json()["overallScore"] == 66

        # Unregistered video -> falls back to HttpScoringProvider
        s_other = new_session(client)
        assert upload(client, s_other["id"], name="custom_upload.mp4").status_code == 200
        app.state.pipeline.run_until_idle()
        assert http_calls == [
            ("POST", "/v1/jobs"),
            ("GET", f"/v1/jobs/{s_other['id']}"),
        ]
        assert client.get(f"/api/reports/{s_other['id']}").json()["overallScore"] == 83
        with app.state.db.session() as db:
            raw = db.get(TrainingSession, s_other["id"]).scoring.raw
            assert raw["source"] == "http:suture-scorer@1.2.0"


# ---------------------------------------------------------------------------
# 3. Failed job with userMessage + idempotent retry
# ---------------------------------------------------------------------------


def test_failed_job_user_message_and_idempotent_retry(settings: Settings):
    clock = FakeClock()
    submitted_job_ids: list[str] = []
    attempt = 0
    user_msg = "We couldn't see any instruments. Film from above with the whole practice pad in frame."
    result_payload = _valid_v1_result(overallScore=91)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        if request.method == "POST" and request.url.path == "/v1/jobs":
            fields, _ = _parse_multipart(request)
            submitted_job_ids.append(fields["jobId"])
            attempt += 1
            return httpx.Response(202, json={"jobId": fields["jobId"], "status": "queued"})
        if request.method == "GET" and request.url.path.startswith("/v1/jobs/"):
            if attempt == 1:
                return httpx.Response(
                    200,
                    json={
                        "status": "failed",
                        "error": {
                            "code": "no_instruments_detected",
                            "userMessage": user_msg,
                            "message": "detector found 0 tools in 2800 frames",
                            "retryable": True,
                        },
                    },
                )
            return httpx.Response(
                200,
                json={"status": "succeeded", "progress": 1.0, "stage": "score_dimensions", "result": result_payload},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    http_provider = HttpScoringProvider(
        api_client,
        timeout_s=30.0,
        poll_interval_s=0.5,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )

    app = create_app(replace(settings, scoring_provider="mock"))
    app.state.pipeline.scoring = http_provider

    with TestClient(app) as client:
        login(client)
        s = new_session(client)
        assert upload(client, s["id"], name="dark_run.mp4").status_code == 200
        app.state.pipeline.run_until_idle()

        failed = client.get(f"/api/sessions/{s['id']}").json()
        assert failed["status"] == "failed"
        assert failed["error"] == user_msg

        retry_res = client.post(f"/api/sessions/{s['id']}/retry")
        assert retry_res.status_code == 200
        assert retry_res.json()["status"] == "uploaded"

        app.state.pipeline.run_until_idle()
        ready = client.get(f"/api/sessions/{s['id']}").json()
        assert ready["status"] == "ready"
        assert ready["overallScore"] == 91
        assert submitted_job_ids == [s["id"], s["id"]]


def test_failed_without_user_message_and_cancelled(tmp_path: Path):
    video = _make_video_file(tmp_path)
    clock = FakeClock()

    def make_provider(poll_body: dict[str, Any]) -> HttpScoringProvider:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"jobId": "j1", "status": "queued"})
            return httpx.Response(200, json=poll_body)

        client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
        return HttpScoringProvider(client, sleep_fn=clock.sleep, clock_fn=clock.clock)

    ctx = ScoringContext(
        session_id="j1",
        task_id="simple-suturing",
        task_name="Simple Suturing Practice",
        video_path=video,
        duration_s=10.0,
    )

    tech_fail = make_provider(
        {"status": "failed", "error": {"code": "gpu_oom", "message": "CUDA OOM", "retryable": True}}
    )
    with pytest.raises(ScoringServiceError) as exc_info:
        tech_fail.score(ctx)
    assert exc_info.value.code == "gpu_oom"
    assert exc_info.value.retryable is True
    assert "CUDA OOM" in str(exc_info.value)

    cancelled = make_provider({"status": "cancelled"})
    with pytest.raises(UserFacingError, match="cancelled"):
        cancelled.score(ctx)


# ---------------------------------------------------------------------------
# 4. HTTP 429, 413/415/422, 401, network errors, delete, and poll timeout
# ---------------------------------------------------------------------------


def test_http_429_retry_after_backoff_and_success(tmp_path: Path):
    video = _make_video_file(tmp_path)
    clock = FakeClock()
    post_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_attempts
        if request.method == "POST" and request.url.path == "/v1/jobs":
            post_attempts += 1
            if post_attempts == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "3"},
                    json={"error": {"code": "rate_limited", "message": "queue full", "retryable": True}},
                )
            return httpx.Response(202, json={"jobId": "job-429", "status": "queued"})
        if request.method == "GET" and request.url.path == "/v1/jobs/job-429":
            return httpx.Response(
                200,
                json={"status": "succeeded", "progress": 1.0, "stage": "score_dimensions", "result": _valid_v1_result()},
            )
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    provider = HttpScoringProvider(
        api_client,
        timeout_s=20.0,
        poll_interval_s=1.0,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    ctx = ScoringContext(
        session_id="job-429",
        task_id="simple-suturing",
        task_name="Simple Suturing Practice",
        video_path=video,
        duration_s=95.5,
    )
    raw = provider.score(ctx)
    assert raw["overallScore"] == 78
    assert post_attempts == 2
    assert clock.sleeps == [3.0]


@pytest.mark.parametrize(
    ("status_code", "code", "user_message", "expected_substr"),
    [
        (413, "video_too_large", None, "size limit"),
        (415, "unsupported_format", None, "format could not be decoded"),
        (422, "unsupported_task", None, "not currently supported"),
        (422, "unsupported_task", "Custom unsupported task guidance.", "Custom unsupported task guidance."),
        (400, "bad_request", "Please record at least 10 seconds.", "Please record at least 10 seconds."),
    ],
)
def test_http_client_media_errors_raise_user_facing_error(
    tmp_path: Path,
    status_code: int,
    code: str,
    user_message: str | None,
    expected_substr: str,
):
    video = _make_video_file(tmp_path)
    err_body: dict[str, Any] = {"code": code, "message": "technical detail", "retryable": False}
    if user_message is not None:
        err_body["userMessage"] = user_message

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": err_body})

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    with pytest.raises(UserFacingError) as exc_info:
        api_client.submit_job(job_id="j-err", task_id="simple-suturing", video_path=video)
    assert expected_substr in str(exc_info.value)


@pytest.mark.parametrize("status_code", [401, 403, 500, 503])
def test_http_auth_and_server_errors_raise_scoring_service_error(tmp_path: Path, status_code: int):
    video = _make_video_file(tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"error": {"code": "unauthorized" if status_code < 500 else "internal_error", "message": "boom"}},
        )

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    with pytest.raises(ScoringServiceError) as exc_info:
        api_client.submit_job(job_id="j-auth", task_id="simple-suturing", video_path=video)
    assert exc_info.value.status_code == status_code
    assert exc_info.value.retryable is (status_code >= 500)


def test_http_network_error_raises_scoring_service_error(tmp_path: Path):
    video = _make_video_file(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    with pytest.raises(ScoringServiceError) as exc_info:
        api_client.submit_job(job_id="j-net", task_id="simple-suturing", video_path=video)
    assert exc_info.value.code == "network_error"
    assert exc_info.value.retryable is True


def test_poll_timeout_does_not_call_delete(tmp_path: Path):
    video = _make_video_file(tmp_path)
    clock = FakeClock()
    methods_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods_seen.append(request.method)
        if request.method == "POST" and request.url.path == "/v1/jobs":
            return httpx.Response(202, json={"jobId": "job-timeout", "status": "queued"})
        if request.method == "GET" and request.url.path == "/v1/jobs/job-timeout":
            return httpx.Response(200, json={"status": "running", "progress": 0.4, "stage": "track_hands"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    provider = HttpScoringProvider(
        api_client,
        timeout_s=5.0,
        poll_interval_s=2.0,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    ctx = ScoringContext(
        session_id="job-timeout",
        task_id="simple-suturing",
        task_name="Simple Suturing Practice",
        video_path=video,
        duration_s=30.0,
    )
    with pytest.raises(TimeoutError):
        provider.score(ctx)

    assert "DELETE" not in methods_seen
    assert methods_seen[0] == "POST"
    assert clock.now == 5.0
    assert clock.sleeps == [2.0, 2.0, 1.0]


def test_delete_job_and_validation_guards(tmp_path: Path):
    with pytest.raises(ValueError):
        ScoringApiClient("   ")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE" and request.url.path == "/v1/jobs/job-204":
            return httpx.Response(204)
        if request.method == "DELETE" and request.url.path == "/v1/jobs/job-200":
            return httpx.Response(200, json={"jobId": "job-200", "status": "cancelled"})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    api_client = ScoringApiClient("http://scoring.test:9000", transport=httpx.MockTransport(handler))
    assert api_client.delete_job("job-204") is None
    assert api_client.delete_job("job-200") == {"jobId": "job-200", "status": "cancelled"}

    provider = HttpScoringProvider(api_client)
    missing_ctx = ScoringContext(
        session_id="missing",
        task_id="simple-suturing",
        task_name="Simple Suturing Practice",
        video_path=tmp_path / "does-not-exist.mp4",
        duration_s=10.0,
    )
    with pytest.raises(FileNotFoundError):
        provider.score(missing_ctx)


# ---------------------------------------------------------------------------
# 5. validate_scoring_result_v1 contract tests
# ---------------------------------------------------------------------------


def test_scoring_contract_valid_and_schema_shape():
    assert SCORING_RESULT_V1_JSON_SCHEMA["properties"]["schemaVersion"]["const"] == 1
    assert "narrative" in SCORING_RESULT_V1_JSON_SCHEMA["not"]["required"]

    payload = _valid_v1_result()
    validated = validate_scoring_result_v1(payload)
    assert validated["schemaVersion"] == 1
    assert validated["overallScore"] == 78
    assert validated["model"] == {"name": "suture-scorer", "version": "1.2.0"}
    assert validated is not payload
    validated["notes"].append("mutated")
    assert len(payload["notes"]) == 1


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda p: p.update({"schemaVersion": 2}), "schemaVersion"),
        (lambda p: p.update({"schemaVersion": True}), "schemaVersion"),
        (lambda p: p.update({"overallScore": 101}), "overallScore"),
        (lambda p: p.update({"overallScore": -1}), "overallScore"),
        (lambda p: p.update({"overallScore": True}), "overallScore"),
        (lambda p: p.update({"confidence": 1.2}), "confidence"),
        (lambda p: p.update({"confidence": float("nan")}), "confidence"),
        (lambda p: p.update({"completed": "yes"}), "completed"),
        (lambda p: p.update({"durationSeconds": -0.5}), "durationSeconds"),
        (lambda p: p.update({"dimensions": []}), "dimensions"),
        (
            lambda p: p["dimensions"].append({"key": "efficiency", "score": 70}),
            "Duplicate dimension key",
        ),
        (
            lambda p: p["dimensions"].append({"key": "unknown_dim", "score": 70}),
            "dimensions",
        ),
        (
            lambda p: p["dimensions"][0].update({"score": True}),
            "score",
        ),
        (
            lambda p: p["dimensions"][0]["metrics"].update({"bad": True}),
            "metrics",
        ),
        (
            lambda p: p["events"][1].update({"endT": 10.0}),  # endT < t (34.5)
            "endT",
        ),
        (
            lambda p: p["events"].append(
                {"t": 5.0, "severity": "normal", "code": "late", "label": "Out of order"}
            ),
            "ascending",
        ),
        (
            lambda p: p["events"][0].update({"label": "x" * 61}),
            "label",
        ),
        (
            lambda p: p["events"][0].update({"severity": "critical"}),
            "severity",
        ),
        (
            lambda p: p.update({"narrative": {"summary": "injected"}}),
            "narrative",
        ),
        (lambda p: p.pop("model"), "model"),
        (lambda p: p["model"].update({"version": ""}), "model.version"),
        (lambda p: p.update({"processingMs": -5}), "processingMs"),
        (lambda p: p.update({"processingMs": False}), "processingMs"),
        (lambda p: p.update({"notes": [123]}), "notes"),
    ],
)
def test_scoring_contract_rejects_invalid_payloads(mutator, match: str):
    payload = copy.deepcopy(_valid_v1_result())
    mutator(payload)
    with pytest.raises(ScoringContractError, match=match):
        validate_scoring_result_v1(payload)


def test_scoring_contract_allow_narrative_override():
    payload = _valid_v1_result(narrative={"summary": "Hand-written demo summary."})
    with pytest.raises(ScoringContractError, match="narrative"):
        validate_scoring_result_v1(payload, allow_narrative=False)
    validated = validate_scoring_result_v1(payload, allow_narrative=True)
    assert validated["narrative"] == {"summary": "Hand-written demo summary."}


# ---------------------------------------------------------------------------
# 6. ProviderRegistry tests
# ---------------------------------------------------------------------------


def test_provider_registry_custom_and_unknown_key(settings: Settings):
    registry: ProviderRegistry[str] = ProviderRegistry("custom provider")
    registry.register(" Alpha ", lambda s: f"alpha:{s.scoring_url}")
    registry.register("beta", lambda _s: "beta")

    assert registry.list_keys() == ["alpha", "beta"]
    assert registry.build("ALPHA", settings) == f"alpha:{settings.scoring_url}"

    with pytest.raises(ValueError) as exc_info:
        registry.build("gamma", settings)
    msg = str(exc_info.value)
    assert "gamma" in msg
    assert "alpha" in msg and "beta" in msg


def test_builtin_provider_registry_and_demo_fallback_validation(settings: Settings):
    assert {"demo", "http", "mock"} <= set(default_scoring_registry.list_keys())

    http_provider = build_scoring_provider(
        replace(settings, scoring_provider="http", scoring_url="http://127.0.0.1:9100")
    )
    assert isinstance(http_provider, HttpScoringProvider)
    assert http_provider.client.base_url == "http://127.0.0.1:9100"

    demo_http = build_scoring_provider(
        replace(settings, scoring_provider="demo", demo_fallback="http")
    )
    assert isinstance(demo_http, DemoScoringProvider)
    assert isinstance(demo_http.fallback, HttpScoringProvider)

    with pytest.raises(ValueError, match="own fallback"):
        build_scoring_provider(replace(settings, scoring_provider="demo", demo_fallback="demo"))

    with pytest.raises(ValueError, match="Unknown demo fallback"):
        build_scoring_provider(replace(settings, scoring_provider="demo", demo_fallback="bogus"))

    with pytest.raises(ValueError, match="Unknown scoring provider"):
        build_scoring_provider(replace(settings, scoring_provider="nonexistent"))

    with pytest.raises(ValueError, match="Unknown report provider"):
        build_report_provider(replace(settings, report_provider="nonexistent"))
