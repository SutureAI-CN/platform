"""Local disk storage for uploaded training videos."""

from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

ALLOWED_VIDEO_TYPES = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
}
_EXT_TO_TYPE = {ext: mime for mime, ext in ALLOWED_VIDEO_TYPES.items()}

_CHUNK = 1024 * 1024


class UploadTooLarge(Exception):
    pass


@dataclass(frozen=True)
class StoredFile:
    relative_path: str
    size_bytes: int
    sha256: str


def sanitize_original_filename(filename: str | None, max_len: int = 255) -> str | None:
    """Strip POSIX/Windows path prefixes and control characters from a client filename."""
    if not filename:
        return None
    cleaned = filename.replace("\\", "/").rstrip("/")
    basename = cleaned.rsplit("/", 1)[-1]
    basename = "".join(ch for ch in basename if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not basename or basename in {".", ".."}:
        return None
    return basename[:max_len]


def safe_video_path(video_dir: Path, relative_path: str | None) -> Path | None:
    """Resolve ``relative_path`` under ``video_dir``, returning None on path traversal/escape."""
    if not relative_path or not isinstance(relative_path, str):
        return None
    try:
        root = video_dir.resolve()
        candidate = (root / relative_path).resolve()
    except OSError:
        return None
    if candidate == root or not candidate.is_relative_to(root):
        return None
    return candidate


def resolve_video_type(content_type: str | None, filename: str | None) -> str | None:
    """Browsers sometimes send an empty or generic type (e.g. .mkv); fall back to the extension."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in ALLOWED_VIDEO_TYPES:
        return ct
    safe_name = sanitize_original_filename(filename) or ""
    ext = Path(safe_name).suffix.lower()
    return _EXT_TO_TYPE.get(ext)


def save_stream(src: BinaryIO, video_dir: Path, name: str, max_bytes: int) -> StoredFile:
    """Copy ``src`` to ``video_dir/name`` atomically, hashing as we go."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive integer, got {max_bytes!r}.")
    if (
        not name
        or "/" in name
        or "\\" in name
        or name in {".", ".."}
        or Path(name).name != name
    ):
        raise ValueError(f"Invalid target filename: {name!r}.")

    video_dir.mkdir(parents=True, exist_ok=True)
    final = video_dir / name
    # Unique per-upload temp name (no collisions between concurrent uploads); plain
    # exclusive open keeps the umask-default file mode, unlike mkstemp's 0600.
    tmp_path: Path | None = video_dir / f".{name}.{secrets.token_hex(8)}.part"
    digest = hashlib.sha256()
    size = 0
    try:
        with open(tmp_path, "xb") as out:
            while chunk := src.read(_CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise UploadTooLarge
                digest.update(chunk)
                out.write(chunk)
        os.replace(tmp_path, final)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
    return StoredFile(relative_path=name, size_bytes=size, sha256=digest.hexdigest())


def delete_quietly(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
