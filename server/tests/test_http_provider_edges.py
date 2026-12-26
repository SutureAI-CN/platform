from __future__ import annotations

import copy
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import SessionStatus, TrainingSession
from app.providers.base import ScoringContext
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
from app.services.pipeline import REPORT_SPAN, Pipeline
from tests.conftest import login
from tests.test_api import FAKE_MP4, new_session, upload


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _make_ctx(video: Path, *, session_id: str = "job-edge", original_filename: str | None = None) -> ScoringContext:
    return ScoringContext(
        session_id=session_id,
        task_id="simple-suturing",
        task_name="Simple Suturing Practice",
        video_path=video,
        duration_s=10.0,
        original_filename=original_filename,
    )


def _valid_result() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "overallScore": 80,
        "confidence": 0.85,
        "completed": True,
        "durationSeconds": 10.0,
        "dimensions": [{"key": "efficiency", "score": 80}],
        "events": [],
        "notes": [],
        "model": {"name": "suture-scorer", "version": "1.0.0"},
    }


@pytest.mark.parametrize(
    "bad_status",
    [["running"], {"phase": "running"}, None, 3],
)
def test_non_string_job_status_raises_invalid_response(tmp_path: Path, bad_status: Any) -> None:
    video = tmp_path / "practice.mp4"
    video.write_bytes(b"fake-mp4-bytes")
    clock = _FakeClock()
    get_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls
        if request.method == "POST" and request.url.path == "/v1/jobs":
            return httpx.Response(202, json={"jobId": "job-bad", "status": "queued"})
        if request.method == "GET" and request.url.path == "/v1/jobs/job-bad":
            get_calls += 1
            return httpx.Response(200, json={"status": bad_status, "progress": 0.5})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    api_client = ScoringApiClient(
        "http://scoring.test:9000", transport=httpx.MockTransport(handler)
    )
    provider = HttpScoringProvider(
        api_client,
        timeout_s=10.0,
        poll_interval_s=1.0,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    ctx = _make_ctx(video, session_id="job-bad")

    with pytest.raises(ScoringServiceError) as exc_info:
        provider.score(ctx)

    assert exc_info.value.code == "invalid_response"
    assert exc_info.value.retryable is False
    assert "Unexpected job status" in str(exc_info.value)
    assert get_calls == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("bad_val", [0, 0.0, -1.5, math.nan, math.inf, -math.inf, True, False])
def test_client_and_provider_reject_non_positive_or_non_finite_timeouts(bad_val: Any) -> None:
    with pytest.raises(ValueError, match="request_timeout_s"):
        ScoringApiClient("http://scoring.test:9000", request_timeout_s=bad_val)
    with pytest.raises(ValueError, match="upload_timeout_s"):
        ScoringApiClient("http://scoring.test:9000", upload_timeout_s=bad_val)

    client = ScoringApiClient("http://scoring.test:9000")
    with pytest.raises(ValueError, match="timeout_s"):
        HttpScoringProvider(client, timeout_s=bad_val)
    with pytest.raises(ValueError, match="poll_interval_s"):
        HttpScoringProvider(client, poll_interval_s=bad_val)


@pytest.mark.parametrize("bad_duration", [-0.1, math.nan, math.inf, True])
def test_submit_job_rejects_invalid_duration_and_blank_ids(
    tmp_path: Path, bad_duration: Any
) -> None:
    video = tmp_path / "practice.mp4"
    video.write_bytes(b"fake-mp4-bytes")
    client = ScoringApiClient("http://scoring.test:9000")

    with pytest.raises(ValueError, match="job_id"):
        client.submit_job(job_id="   ", task_id="simple-suturing", video_path=video)
    with pytest.raises(ValueError, match="task_id"):
        client.submit_job(job_id="job-1", task_id="", video_path=video)
    with pytest.raises(ValueError, match="duration_s"):
        client.submit_job(
            job_id="job-1",
            task_id="simple-suturing",
            video_path=video,
            duration_s=bad_duration,
        )
    with pytest.raises(ValueError, match="job_id"):
        client.get_job(" ")
    with pytest.raises(ValueError, match="job_id"):
        client.delete_job("")


def test_job_id_url_encoding_and_windows_filename_sanitization(tmp_path: Path) -> None:
    video = tmp_path / "fallback.mp4"
    video.write_bytes(b"fake-mp4-bytes")
    seen_paths: list[str] = []
    uploaded_filenames: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode("ascii"))
        if request.method == "POST":
            raw_msg = (
                f"Content-Type: {request.headers['content-type']}\r\n"
                "MIME-Version: 1.0\r\n\r\n"
            ).encode("ascii") + request.content
            msg = BytesParser(policy=email_policy).parsebytes(raw_msg)
            for part in msg.iter_parts():
                if part.get_param("name", header="content-disposition") == "video":
                    uploaded_filenames.append(
                        part.get_param("filename", header="content-disposition")
                    )
            return httpx.Response(202, json={"jobId": "ok", "status": "queued"})
        if request.method == "GET":
            return httpx.Response(200, json={"status": "queued"})
        if request.method == "DELETE":
            return httpx.Response(204)
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    client = ScoringApiClient(
        "http://scoring.test:9000", transport=httpx.MockTransport(handler)
    )
    client.submit_job(
        job_id="job-1",
        task_id="simple-suturing",
        video_path=video,
        original_filename=r"C:\Users\alice\Desktop\attempt_01.mp4",
    )
    client.submit_job(
        job_id="job-2",
        task_id="simple-suturing",
        video_path=video,
        original_filename="../..",
    )
    client.get_job("../health?debug=1")
    client.delete_job("a/b#c")

    assert uploaded_filenames == ["attempt_01.mp4", "fallback.mp4"]
    assert seen_paths[2] == "/v1/jobs/..%2Fhealth%3Fdebug%3D1"
    assert seen_paths[3] == "/v1/jobs/a%2Fb%23c"


def test_failed_job_strict_retryable_and_whitespace_error_defaults(tmp_path: Path) -> None:
    video = tmp_path / "practice.mp4"
    video.write_bytes(b"fake-mp4-bytes")
    clock = _FakeClock()

    def make_provider(poll_payload: dict[str, Any]) -> HttpScoringProvider:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(202, json={"jobId": "job-fail", "status": "queued"})
            return httpx.Response(200, json=poll_payload)

        client = ScoringApiClient(
            "http://scoring.test:9000", transport=httpx.MockTransport(handler)
        )
        return HttpScoringProvider(
            client, timeout_s=10.0, poll_interval_s=1.0, sleep_fn=clock.sleep, clock_fn=clock.clock
        )

    ctx = _make_ctx(video, session_id="job-fail")

    # String "false" must NOT coerce via bool("false") -> True; whitespace code/message must fallback.
    provider = make_provider(
        {
            "status": "failed",
            "error": {
                "code": "   ",
                "message": "\t\n",
                "retryable": "false",
            },
        }
    )
    with pytest.raises(ScoringServiceError) as exc_info:
        provider.score(ctx)
    assert exc_info.value.code == "scoring_failed"
    assert exc_info.value.retryable is False
    assert str(exc_info.value) == "scoring_failed: Video scoring failed."

    # Non-dict error field still falls back cleanly without crashing.
    provider_non_dict = make_provider({"status": "failed", "error": "raw-error"})
    with pytest.raises(ScoringServiceError) as exc_info2:
        provider_non_dict.score(ctx)
    assert exc_info2.value.code == "scoring_failed"
    assert exc_info2.value.retryable is False


def test_poll_429_retry_after_variants_and_timeout(tmp_path: Path) -> None:
    video = tmp_path / "practice.mp4"
    video.write_bytes(b"fake-mp4-bytes")
    clock = _FakeClock()
    future_http_date = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=3), usegmt=True
    )
    poll_responses = [
        httpx.Response(429, headers={"Retry-After": "2.5"}, json={"error": {"message": "busy"}}),
        httpx.Response(429, headers={"Retry-After": "not-a-number"}, json={"error": {"message": "busy"}}),
        httpx.Response(429, headers={"Retry-After": "-5"}, json={"error": {"message": "busy"}}),
        httpx.Response(429, headers={"Retry-After": future_http_date}, json={"error": {"message": "busy"}}),
        httpx.Response(200, json={"status": "succeeded", "progress": 1.0, "result": _valid_result()}),
    ]
    poll_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_idx
        if request.method == "POST":
            return httpx.Response(202, json={"jobId": "job-429-poll", "status": "queued"})
        resp = poll_responses[poll_idx]
        poll_idx += 1
        return resp

    client = ScoringApiClient(
        "http://scoring.test:9000", transport=httpx.MockTransport(handler)
    )
    provider = HttpScoringProvider(
        client, timeout_s=30.0, poll_interval_s=1.0, sleep_fn=clock.sleep, clock_fn=clock.clock
    )
    raw = provider.score(_make_ctx(video, session_id="job-429-poll"))
    assert raw["overallScore"] == 80
    assert clock.sleeps[:3] == [2.5, 1.0, 1.0]
    assert 0.0 < clock.sleeps[3] <= 4.0

    # Sustained 429 during poll must hit deadline with TimeoutError chained from ScoringServiceError
    clock2 = _FakeClock()

    def always_429(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"jobId": "job-429-timeout", "status": "queued"})
        return httpx.Response(429, headers={"Retry-After": "10"}, json={"error": {"message": "busy"}})

    client2 = ScoringApiClient(
        "http://scoring.test:9000", transport=httpx.MockTransport(always_429)
    )
    provider2 = HttpScoringProvider(
        client2, timeout_s=4.0, poll_interval_s=1.0, sleep_fn=clock2.sleep, clock_fn=clock2.clock
    )
    with pytest.raises(TimeoutError) as timeout_exc:
        provider2.score(_make_ctx(video, session_id="job-429-timeout"))
    assert isinstance(timeout_exc.value.__cause__, ScoringServiceError)
    assert clock2.sleeps == [4.0]


def test_invalid_json_non_object_and_contract_violation_on_succeeded(tmp_path: Path) -> None:
    video = tmp_path / "practice.mp4"
    video.write_bytes(b"fake-mp4-bytes")

    bad_json_client = ScoringApiClient(
        "http://scoring.test:9000",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=b"not-json")),
    )
    with pytest.raises(ScoringServiceError) as exc1:
        bad_json_client.get_job("job-1")
    assert exc1.value.code == "invalid_response"
    assert exc1.value.retryable is False

    list_json_client = ScoringApiClient(
        "http://scoring.test:9000",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=["not", "an", "object"])),
    )
    with pytest.raises(ScoringServiceError) as exc2:
        list_json_client.get_job("job-1")
    assert exc2.value.code == "invalid_response"

    def bad_result_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"jobId": "job-bad-v1", "status": "queued"})
        return httpx.Response(
            200,
            json={
                "status": "succeeded",
                "progress": 1.0,
                "result": {**_valid_result(), "narrative": {"summary": "forbidden"}},
            },
        )

    clock = _FakeClock()
    provider = HttpScoringProvider(
        ScoringApiClient(
            "http://scoring.test:9000", transport=httpx.MockTransport(bad_result_handler)
        ),
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )
    with pytest.raises(ScoringContractError, match="narrative"):
        provider.score(_make_ctx(video, session_id="job-bad-v1"))


def test_scoring_contract_enforces_dimension_additional_properties_and_metrics_type() -> None:
    dim_schema = SCORING_RESULT_V1_JSON_SCHEMA["properties"]["dimensions"]["items"]
    assert dim_schema["additionalProperties"] is False
    assert dim_schema["properties"]["metrics"]["type"] == "object"

    # Extra unexpected field in dimensions[*] must be rejected per JSON Schema
    extra_dim_payload = copy.deepcopy(_valid_result())
    extra_dim_payload["dimensions"][0]["weight"] = 0.2
    with pytest.raises(ScoringContractError, match="unexpected field"):
        validate_scoring_result_v1(extra_dim_payload)

    # Explicit null or non-dict metrics must be rejected per JSON Schema
    for bad_metrics in (None, [], "bad"):
        bad_metrics_payload = copy.deepcopy(_valid_result())
        bad_metrics_payload["dimensions"][0]["metrics"] = bad_metrics
        with pytest.raises(ScoringContractError, match=r"dimensions\[0\]\.metrics"):
            validate_scoring_result_v1(bad_metrics_payload)

    # Blank metric key or non-finite metric value must be rejected
    blank_key_payload = copy.deepcopy(_valid_result())
    blank_key_payload["dimensions"][0]["metrics"] = {"   ": 1.0}
    with pytest.raises(ScoringContractError, match="non-empty strings"):
        validate_scoring_result_v1(blank_key_payload)

    nan_metric_payload = copy.deepcopy(_valid_result())
    nan_metric_payload["dimensions"][0]["metrics"] = {"idleRatio": math.nan}
    with pytest.raises(ScoringContractError, match="finite number"):
        validate_scoring_result_v1(nan_metric_payload)

    # Omitting metrics or passing empty dict remains valid
    valid_empty_metrics = copy.deepcopy(_valid_result())
    valid_empty_metrics["dimensions"][0]["metrics"] = {}
    cleaned = validate_scoring_result_v1(valid_empty_metrics)
    assert cleaned["dimensions"] == [{"key": "efficiency", "score": 80, "metrics": {}}]


def test_pipeline_retry_after_http_scoring_failure_and_report_failure(
    settings: Settings,
) -> None:
    clock = _FakeClock()
    http_post_calls = 0
    fail_http = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_post_calls
        if request.method == "POST" and request.url.path == "/v1/jobs":
            http_post_calls += 1
            if fail_http:
                return httpx.Response(
                    503,
                    json={"error": {"code": "service_unavailable", "message": "upstream down"}},
                )
            return httpx.Response(202, json={"jobId": "ok", "status": "queued"})
        if request.method == "GET" and request.url.path.startswith("/v1/jobs/"):
            return httpx.Response(
                200,
                json={"status": "succeeded", "progress": 1.0, "result": _valid_result()},
            )
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    api_client = ScoringApiClient(
        "http://scoring.test:9000", transport=httpx.MockTransport(handler)
    )
    http_provider = HttpScoringProvider(
        api_client,
        timeout_s=10.0,
        poll_interval_s=1.0,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
    )

    app = create_app(replace(settings, scoring_provider="mock"))
    app.state.pipeline.scoring = http_provider

    with TestClient(app) as client:
        login(client)
        session = new_session(client, task_id="simple-suturing")
        sid = session["id"]
        assert upload(client, sid, data=FAKE_MP4, name="retry_case.mp4").status_code == 200

        # 1. HTTP scoring fails -> session becomes failed with no saved scoring
        app.state.pipeline.run_until_idle()
        with app.state.db.session() as db:
            ts = db.get(TrainingSession, sid)
            assert ts is not None
            assert ts.status == SessionStatus.FAILED.value
            assert ts.scoring is None
            assert "upstream down" in (ts.error or "")

            # Retry requeues to uploaded (progress=0.0, error cleared)
            Pipeline.retry(db, ts)
            assert ts.status == SessionStatus.UPLOADED.value
            assert ts.progress == 0.0
            assert ts.stage is None
            assert ts.error is None

            # Retrying a non-failed session raises ValueError
            with pytest.raises(ValueError, match="Only failed sessions"):
                Pipeline.retry(db, ts)

        # 2. HTTP scoring now succeeds, but report generation fails -> retry must resume from scored
        fail_http = False
        original_generate = app.state.pipeline.reporter.generate
        report_attempts = 0

        def flaky_generate(ctx: Any) -> dict[str, Any]:
            nonlocal report_attempts
            report_attempts += 1
            if report_attempts == 1:
                raise RuntimeError("transient report template failure")
            return original_generate(ctx)

        app.state.pipeline.reporter.generate = flaky_generate  # type: ignore[method-assign]
        app.state.pipeline.run_until_idle()
        assert http_post_calls == 2

        with app.state.db.session() as db:
            ts = db.get(TrainingSession, sid)
            assert ts is not None
            assert ts.status == SessionStatus.FAILED.value
            assert ts.scoring is not None
            assert "transient report template failure" in (ts.error or "")

            Pipeline.retry(db, ts)
            assert ts.status == SessionStatus.SCORED.value
            assert ts.progress == REPORT_SPAN[0]
            assert ts.stage is None
            assert ts.error is None

        # Resuming from SCORED must NOT re-call HTTP scoring service
        app.state.pipeline.run_until_idle()
        assert http_post_calls == 2
        assert report_attempts == 2
        done = client.get(f"/api/sessions/{sid}").json()
        assert done["status"] == "ready"
        assert done["overallScore"] == 80

        # 3. Failed session with no video resets to CREATED with progress=None
        empty_session = new_session(client, task_id="simple-suturing")
        empty_sid = empty_session["id"]
        with app.state.db.session() as db:
            ts_empty = db.get(TrainingSession, empty_sid)
            assert ts_empty is not None
            ts_empty.status = SessionStatus.FAILED.value
            ts_empty.progress = 0.25
            ts_empty.stage = "verify"
            ts_empty.error = "upload failed"
            db.commit()

            Pipeline.retry(db, ts_empty)
            assert ts_empty.status == SessionStatus.CREATED.value
            assert ts_empty.progress is None
            assert ts_empty.stage is None
            assert ts_empty.error is None


def test_progress_writer_throttling_monotonicity_invalid_values_and_db_error_recovery(
    settings: Settings,
) -> None:
    app = create_app(replace(settings, scoring_provider="mock"))

    with TestClient(app) as client:
        login(client)
        session = new_session(client, task_id="simple-suturing")
        sid = session["id"]
        assert upload(client, sid, data=FAKE_MP4, name="progress.mp4").status_code == 200

        pipeline = app.state.pipeline
        write = pipeline._progress_writer(sid, 0.02, 0.80)

        db_session_calls = 0
        fail_next_write = False
        real_session_fn = pipeline.database.session

        def tracked_session():
            nonlocal db_session_calls, fail_next_write
            db_session_calls += 1
            if fail_next_write:
                fail_next_write = False
                raise RuntimeError("simulated db lock")
            return real_session_fn()

        pipeline.database.session = tracked_session  # type: ignore[method-assign]
        try:
            # Invalid / non-finite fractions are ignored with 0 DB writes
            for bad_frac in (math.nan, math.inf, -math.inf, True, False, None, "0.5"):
                write(bad_frac, "verify")  # type: ignore[arg-type]
            assert db_session_calls == 0

            # First valid write persists mapped value: 0.02 + 0.78 * 0.5 = 0.41
            write(0.5, "track_hands")
            assert db_session_calls == 1

            # Sub-0.005 delta in same stage is throttled (0.78 * 0.004 = 0.00312 < 0.005)
            write(0.504, "track_hands")
            assert db_session_calls == 1

            # Stage change bypasses throttle AND clamps progress so it never regresses
            write(0.1, "segment_steps")
            assert db_session_calls == 2
            with real_session_fn() as db:
                ts = db.get(TrainingSession, sid)
                assert ts is not None
                assert ts.stage == "segment_steps"
                assert ts.progress == pytest.approx(0.41)

            # Transient DB failure must NOT poison cached last state; retrying same call succeeds
            fail_next_write = True
            with pytest.raises(RuntimeError, match="simulated db lock"):
                write(0.9, "score_dimensions")
            assert db_session_calls == 3

            write(0.9, "score_dimensions")
            assert db_session_calls == 4
            with real_session_fn() as db:
                ts = db.get(TrainingSession, sid)
                assert ts is not None
                assert ts.stage == "score_dimensions"
                assert ts.progress == pytest.approx(round(0.02 + 0.78 * 0.9, 4))
        finally:
            pipeline.database.session = real_session_fn  # type: ignore[method-assign]
