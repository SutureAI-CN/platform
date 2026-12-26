from __future__ import annotations

import io
import stat
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import TrainingSession, User
from app.security import hash_password, verify_password
from app.services import storage
from tests.conftest import login
from tests.test_api import FAKE_MP4, new_session, upload


def test_verify_password_handles_valid_and_malformed_hashes_safely() -> None:
    hashed = hash_password("suture-secret-123")
    assert verify_password("suture-secret-123", hashed) is True
    assert verify_password("wrong-password", hashed) is False

    malformed_samples: list[object] = [
        "",
        None,
        12345,
        "bcrypt$10$abc",
        "scrypt$notint$8$1$AAAA$BBBB",
        "scrypt$16384$8$1$!!!not-base64!!!$BBBB",
        "scrypt$3$8$1$AAAA$BBBB",  # n not power of two
        "scrypt$0$8$1$AAAA$BBBB",  # n < 2
        "scrypt$268435456$8$1$AAAA$BBBB",  # oversized n (DoS guard)
        "scrypt$16384$0$1$AAAA$BBBB",  # r <= 0
        "scrypt$16384$8$0$AAAA$BBBB",  # p <= 0
        "scrypt$16384$8$1$$BBBB",  # empty salt
        "scrypt$16384$8$1$AAAA$",  # empty expected digest
    ]
    for sample in malformed_samples:
        assert verify_password("any", sample) is False  # type: ignore[arg-type]
    assert verify_password(None, hashed) is False  # type: ignore[arg-type]


def test_login_returns_401_not_500_when_stored_password_hash_is_corrupted(
    settings: Settings,
) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        with app.state.db.session() as db:
            alex = db.query(User).filter(User.email == "alex@demo.local").one()
            alex.password_hash = "scrypt$bad$8$1$%%%$%%%"
            db.commit()

        resp = client.post(
            "/api/auth/login",
            json={"email": "alex@demo.local", "password": "suture-local-demo"},
        )
        assert resp.status_code == 401


def test_storage_path_containment_filename_sanitization_and_atomic_stream(
    tmp_path: Path,
) -> None:
    video_dir = tmp_path / "videos"
    video_dir.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")

    # Path traversal and symlink escape must be rejected by safe_video_path
    assert storage.safe_video_path(video_dir, "../secret.txt") is None
    assert storage.safe_video_path(video_dir, str(secret)) is None
    assert storage.safe_video_path(video_dir, ".") is None
    assert storage.safe_video_path(video_dir, "") is None

    escaped_link = video_dir / "link.mp4"
    escaped_link.symlink_to(secret)
    assert storage.safe_video_path(video_dir, "link.mp4") is None

    inside = video_dir / "ok.mp4"
    inside.write_bytes(FAKE_MP4)
    assert storage.safe_video_path(video_dir, "ok.mp4") == inside.resolve()

    # Filename sanitization strips Windows/POSIX paths and control chars
    assert storage.sanitize_original_filename(r"C:\Users\alice\Desktop\clip.mp4") == "clip.mp4"
    assert storage.sanitize_original_filename("../../evil/demo\r\n.mp4") == "demo.mp4"
    assert storage.sanitize_original_filename("../..") is None
    assert storage.resolve_video_type("application/octet-stream", r"C:\tmp\run.MKV ") == "video/x-matroska"

    # save_stream rejects traversal target names and non-positive max_bytes
    with pytest.raises(ValueError, match="Invalid target filename"):
        storage.save_stream(io.BytesIO(b"abc"), video_dir, "../escape.mp4", 1024)
    with pytest.raises(ValueError, match="max_bytes"):
        storage.save_stream(io.BytesIO(b"abc"), video_dir, "ok2.mp4", 0)

    # Saved video keeps the umask-default mode (same as a plain open), not mkstemp's 0600
    stored = storage.save_stream(io.BytesIO(FAKE_MP4), video_dir, "perm.mp4", 1024 * 1024)
    assert stored.size_bytes == len(FAKE_MP4)
    reference = video_dir / "reference.bin"
    with open(reference, "wb"):
        pass
    assert stat.S_IMODE((video_dir / "perm.mp4").stat().st_mode) == stat.S_IMODE(
        reference.stat().st_mode
    )

    # Oversized stream cleans up unique .part file
    with pytest.raises(storage.UploadTooLarge):
        storage.save_stream(io.BytesIO(b"x" * 128), video_dir, "too_big.mp4", 32)
    assert list(video_dir.glob("*.part")) == []
    assert not (video_dir / "too_big.mp4").exists()


def test_video_download_blocks_db_path_traversal_and_upload_sanitizes_and_cleans_up(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(replace(settings, scoring_provider="mock"))
    with TestClient(app) as client:
        login(client)
        s = new_session(client)
        sid = s["id"]

        # Upload with Windows path prefix -> sanitized in persisted session metadata
        res = upload(client, sid, data=FAKE_MP4, name=r"C:\Users\alice\attempt_01.mp4")
        assert res.status_code == 200
        assert res.json()["video"]["originalFilename"] == "attempt_01.mp4"

        # Tamper stored video.path to escape video_dir -> GET /video must return 404
        with app.state.db.session() as db:
            ts = db.get(TrainingSession, sid)
            assert ts is not None and ts.video is not None
            ts.video.path = "../app.db"
            db.commit()
        assert client.get(f"/api/sessions/{sid}/video").status_code == 404

        # If DB commit fails after saving uploaded stream, the video file is deleted (no orphan)
        s2 = new_session(client)
        sid2 = s2["id"]
        before_files = set(settings.video_dir.iterdir())

        from sqlalchemy.orm import Session as SqlSession

        orig_commit = SqlSession.commit
        fail_once = {"armed": True}

        def flaky_commit(self):
            if fail_once["armed"]:
                fail_once["armed"] = False
                raise RuntimeError("simulated db commit failure")
            return orig_commit(self)

        monkeypatch.setattr(SqlSession, "commit", flaky_commit)
        with pytest.raises(RuntimeError, match="simulated db commit failure"):
            upload(client, sid2, data=FAKE_MP4, name="orphan.mp4")

        assert set(settings.video_dir.iterdir()) == before_files
