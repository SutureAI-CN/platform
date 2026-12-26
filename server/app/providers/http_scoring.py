"""HTTP client and ScoringProvider for the external v1 video scoring service.

Protocol specification: ``docs/video-scoring-api.md``.
Low-level HTTP transport and error normalization live in ``ScoringApiClient``;
polling, progress monotonicity, retry backoff, and v1 contract validation live
in ``HttpScoringProvider``.
"""

from __future__ import annotations

import json
import logging
import math
import mimetypes
import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .base import SCORING_STAGES, ScoringContext, UserFacingError
from .scoring_contract import validate_scoring_result_v1

log = logging.getLogger(__name__)

_STAGE_INDEX: dict[str, int] = {stage: idx for idx, stage in enumerate(SCORING_STAGES)}

_DEFAULT_USER_MESSAGES: dict[int, str] = {
    413: (
        "This video exceeds the scoring service size limit. "
        "Please trim or compress the recording and upload again."
    ),
    415: (
        "This video format could not be decoded by the scoring service. "
        "Please export as MP4 (H.264) and try again."
    ),
    422: "This practice task is not currently supported by the scoring service.",
}

_DEFAULT_ERROR_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "unauthorized",
    404: "not_found",
    413: "video_too_large",
    415: "unsupported_format",
    422: "unsupported_task",
    429: "rate_limited",
}


class ScoringServiceError(RuntimeError):
    """Technical failure communicating with or executing on the scoring service."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str = "scoring_service_error",
        retryable: bool = False,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.retry_after_s = retry_after_s


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        if math.isfinite(seconds) and seconds >= 0.0:
            return seconds
        return None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def _extract_error_fields(response: httpx.Response) -> tuple[str, str, str | None, bool]:
    status_code = response.status_code
    default_code = _DEFAULT_ERROR_CODES.get(
        status_code, "internal_error" if status_code >= 500 else "http_error"
    )
    default_retryable = status_code == 429 or status_code >= 500

    try:
        body = response.json()
    except ValueError:
        body = None

    err = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}

    code = err.get("code")
    if not isinstance(code, str) or not code.strip():
        code = default_code

    message = err.get("message")
    if not isinstance(message, str) or not message.strip():
        text = response.text.strip()
        message = text if text else f"HTTP {status_code}"

    raw_user_message = err.get("userMessage")
    user_message = (
        raw_user_message.strip()
        if isinstance(raw_user_message, str) and raw_user_message.strip()
        else None
    )

    raw_retryable = err.get("retryable")
    retryable = raw_retryable if isinstance(raw_retryable, bool) else default_retryable
    return code, message, user_message, retryable


def _require_positive_finite(value: Any, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0.0
    ):
        raise ValueError(f"{name} must be a finite number > 0, got {value!r}.")
    return float(value)


def _require_non_empty_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must not be empty.")
    return value.strip()


def _sanitize_upload_filename(original_filename: str | None, fallback: str) -> str:
    if original_filename:
        # Strip both POSIX '/' and Windows '\' directory prefixes so Linux servers
        # never leak client-side Windows paths (e.g. C:\Users\alice\clip.mp4).
        cleaned = original_filename.replace("\\", "/").rstrip("/")
        basename = cleaned.rsplit("/", 1)[-1].strip()
        if basename and basename not in {".", ".."}:
            return basename
    return fallback


class ScoringApiClient:
    """Low-level HTTP client for the v1 video scoring API."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        request_timeout_s: float = 30.0,
        upload_timeout_s: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned:
            raise ValueError("Scoring service base_url must not be empty.")
        self.base_url = cleaned
        self.api_key = api_key
        self.request_timeout_s = _require_positive_finite(
            request_timeout_s, "request_timeout_s"
        )
        self.upload_timeout_s = _require_positive_finite(
            upload_timeout_s, "upload_timeout_s"
        )
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    def _client(self, timeout_s: float) -> httpx.Client:
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "headers": self._headers(),
            "timeout": timeout_s,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _handle_response(
        self, response: httpx.Response, *, allow_empty: bool = False
    ) -> dict[str, Any] | None:
        status_code = response.status_code
        if 200 <= status_code < 300:
            if allow_empty and (status_code == 204 or not response.content):
                return None
            try:
                data = response.json()
            except ValueError as exc:
                raise ScoringServiceError(
                    "Scoring service returned invalid JSON.",
                    status_code=status_code,
                    code="invalid_response",
                    retryable=False,
                ) from exc
            if not isinstance(data, dict):
                raise ScoringServiceError(
                    "Scoring service returned a non-object JSON response.",
                    status_code=status_code,
                    code="invalid_response",
                    retryable=False,
                )
            return data

        code, message, user_message, retryable = _extract_error_fields(response)

        if status_code == 429:
            retry_after_s = _parse_retry_after(response.headers.get("Retry-After"))
            raise ScoringServiceError(
                message,
                status_code=429,
                code=code,
                retryable=True,
                retry_after_s=retry_after_s,
            )

        if status_code in {401, 403}:
            raise ScoringServiceError(
                message,
                status_code=status_code,
                code=code,
                retryable=False,
            )

        if status_code in _DEFAULT_USER_MESSAGES or (400 <= status_code < 500 and user_message):
            raise UserFacingError(user_message or _DEFAULT_USER_MESSAGES[status_code])

        raise ScoringServiceError(
            message,
            status_code=status_code,
            code=code,
            retryable=retryable,
        )

    def submit_job(
        self,
        *,
        job_id: str,
        task_id: str,
        video_path: Path,
        original_filename: str | None = None,
        duration_s: float | None = None,
        sha256: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_job_id = _require_non_empty_id(job_id, "job_id")
        clean_task_id = _require_non_empty_id(task_id, "task_id")
        upload_name = _sanitize_upload_filename(original_filename, video_path.name)
        mime_type = mimetypes.guess_type(upload_name)[0] or "application/octet-stream"

        data: dict[str, str] = {
            "jobId": clean_job_id,
            "taskId": clean_task_id,
        }
        if duration_s is not None:
            if (
                isinstance(duration_s, bool)
                or not isinstance(duration_s, (int, float))
                or not math.isfinite(duration_s)
                or duration_s < 0.0
            ):
                raise ValueError(
                    f"duration_s must be a finite number >= 0, got {duration_s!r}."
                )
            data["durationSeconds"] = str(duration_s)
        if sha256:
            data["sha256"] = sha256
        if options is not None:
            data["options"] = json.dumps(options)

        try:
            with video_path.open("rb") as fp, self._client(self.upload_timeout_s) as client:
                response = client.post(
                    "/v1/jobs",
                    data=data,
                    files={"video": (upload_name, fp, mime_type)},
                )
        except httpx.HTTPError as exc:
            raise ScoringServiceError(
                f"Scoring service request failed during job submission: {exc}",
                code="network_error",
                retryable=True,
            ) from exc

        result = self._handle_response(response)
        assert result is not None
        return result

    def get_job(self, job_id: str) -> dict[str, Any]:
        clean_job_id = _require_non_empty_id(job_id, "job_id")
        encoded_job_id = quote(clean_job_id, safe="")
        try:
            with self._client(self.request_timeout_s) as client:
                response = client.get(f"/v1/jobs/{encoded_job_id}")
        except httpx.HTTPError as exc:
            raise ScoringServiceError(
                f"Scoring service request failed while polling job {clean_job_id}: {exc}",
                code="network_error",
                retryable=True,
            ) from exc

        result = self._handle_response(response)
        assert result is not None
        return result

    def delete_job(self, job_id: str) -> dict[str, Any] | None:
        clean_job_id = _require_non_empty_id(job_id, "job_id")
        encoded_job_id = quote(clean_job_id, safe="")
        try:
            with self._client(self.request_timeout_s) as client:
                response = client.delete(f"/v1/jobs/{encoded_job_id}")
        except httpx.HTTPError as exc:
            raise ScoringServiceError(
                f"Scoring service request failed while deleting job {clean_job_id}: {exc}",
                code="network_error",
                retryable=True,
            ) from exc

        return self._handle_response(response, allow_empty=True)


class HttpScoringProvider:
    """ScoringProvider backed by an external v1 HTTP video scoring service."""

    name = "http"

    def __init__(
        self,
        client: ScoringApiClient,
        *,
        timeout_s: float = 600.0,
        poll_interval_s: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if not getattr(client, "base_url", "").strip():
            raise ValueError("ScoringApiClient base_url must not be empty.")
        self.client = client
        self.timeout_s = _require_positive_finite(timeout_s, "timeout_s")
        self.poll_interval_s = _require_positive_finite(
            poll_interval_s, "poll_interval_s"
        )
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn

    def _sleep_before_deadline(
        self,
        deadline: float,
        preferred_wait_s: float,
        timeout_msg: str,
        cause: Exception | None = None,
    ) -> None:
        remaining = deadline - self.clock_fn()
        if remaining <= 0:
            raise TimeoutError(timeout_msg) from cause
        wait_s = min(max(0.0, preferred_wait_s), remaining)
        self.sleep_fn(wait_s)
        if self.clock_fn() >= deadline:
            raise TimeoutError(timeout_msg) from cause

    def _submit_with_backoff(self, ctx: ScoringContext, deadline: float) -> dict[str, Any]:
        assert ctx.video_path is not None
        timeout_msg = (
            f"Timed out waiting to submit scoring job {ctx.session_id} "
            f"after {self.timeout_s:.1f}s."
        )
        while True:
            try:
                return self.client.submit_job(
                    job_id=ctx.session_id,
                    task_id=ctx.task_id,
                    video_path=ctx.video_path,
                    original_filename=ctx.original_filename,
                    duration_s=ctx.duration_s,
                    sha256=ctx.video_sha256,
                )
            except ScoringServiceError as exc:
                if exc.status_code != 429:
                    raise
                wait_s = (
                    exc.retry_after_s
                    if exc.retry_after_s is not None and exc.retry_after_s > 0
                    else self.poll_interval_s
                )
                log.info(
                    "Scoring service rate-limited submit for session %s; backing off %.2fs",
                    ctx.session_id,
                    wait_s,
                )
                self._sleep_before_deadline(deadline, wait_s, timeout_msg, cause=exc)

    def score(self, ctx: ScoringContext) -> dict[str, Any]:
        if not getattr(self.client, "base_url", "").strip():
            raise ValueError("Scoring service base_url must not be empty.")
        if ctx.video_path is None or not ctx.video_path.is_file():
            raise FileNotFoundError(
                f"Video file does not exist for session {ctx.session_id}: {ctx.video_path}"
            )

        deadline = self.clock_fn() + self.timeout_s
        self._submit_with_backoff(ctx, deadline)

        monotonic_progress = 0.0
        stage_index = 0  # SCORING_STAGES[0] == "verify"
        poll_timeout_msg = (
            f"Timed out waiting for scoring job {ctx.session_id} "
            f"after {self.timeout_s:.1f}s."
        )

        while True:
            if self.clock_fn() >= deadline:
                raise TimeoutError(poll_timeout_msg)

            try:
                job = self.client.get_job(ctx.session_id)
            except ScoringServiceError as exc:
                if exc.status_code != 429:
                    raise
                wait_s = (
                    exc.retry_after_s
                    if exc.retry_after_s is not None and exc.retry_after_s > 0
                    else self.poll_interval_s
                )
                self._sleep_before_deadline(deadline, wait_s, poll_timeout_msg, cause=exc)
                continue

            status = job.get("status")
            if not isinstance(status, str):
                raise ScoringServiceError(
                    f"Unexpected job status for session {ctx.session_id}: {status!r}",
                    code="invalid_response",
                    retryable=False,
                )

            if status in {"queued", "running"}:
                raw_progress = job.get("progress")
                if (
                    isinstance(raw_progress, (int, float))
                    and not isinstance(raw_progress, bool)
                    and math.isfinite(raw_progress)
                ):
                    clamped = min(1.0, max(0.0, float(raw_progress)))
                    if clamped > monotonic_progress:
                        monotonic_progress = clamped

                raw_stage = job.get("stage")
                if isinstance(raw_stage, str) and raw_stage in _STAGE_INDEX:
                    idx = _STAGE_INDEX[raw_stage]
                    if idx > stage_index:
                        stage_index = idx

                ctx.progress(monotonic_progress, SCORING_STAGES[stage_index])
                self._sleep_before_deadline(deadline, self.poll_interval_s, poll_timeout_msg)
                continue

            if status == "succeeded":
                raw = validate_scoring_result_v1(job.get("result"), allow_narrative=False)
                model = raw["model"]
                raw["source"] = f"http:{model['name']}@{model['version']}"
                ctx.progress(1.0, SCORING_STAGES[-1])
                return raw

            if status == "failed":
                err = job.get("error") if isinstance(job.get("error"), dict) else {}
                raw_user_msg = err.get("userMessage")
                if isinstance(raw_user_msg, str) and raw_user_msg.strip():
                    raise UserFacingError(raw_user_msg.strip())
                raw_code = err.get("code")
                code = (
                    raw_code.strip()
                    if isinstance(raw_code, str) and raw_code.strip()
                    else "scoring_failed"
                )
                raw_message = err.get("message")
                message = (
                    raw_message.strip()
                    if isinstance(raw_message, str) and raw_message.strip()
                    else "Video scoring failed."
                )
                raw_retryable = err.get("retryable")
                retryable = raw_retryable if isinstance(raw_retryable, bool) else False
                raise ScoringServiceError(
                    f"{code}: {message}",
                    code=code,
                    retryable=retryable,
                )

            if status == "cancelled":
                raise UserFacingError("Video analysis was cancelled. Please retry if needed.")

            raise ScoringServiceError(
                f"Unexpected job status for session {ctx.session_id}: {status!r}",
                code="invalid_response",
                retryable=False,
            )
