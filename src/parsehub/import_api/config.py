from __future__ import annotations

import hmac
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse


def _positive_int(name: str, default: int, *, maximum: int | None = None) -> int:
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if value < 1 or (maximum is not None and value > maximum):
        suffix = f" 且不超过 {maximum}" if maximum is not None else ""
        raise ValueError(f"{name} 必须至少为 1{suffix}")
    return value


def _header_safe_token(value: str) -> bool:
    return (
        bool(value)
        and value.isascii()
        and not any(ord(character) < 0x21 or ord(character) == 0x7F for character in value)
    )


@dataclass(frozen=True, slots=True)
class ImportApiConfig:
    api_key: str = field(repr=False)
    bind: str
    port: int
    public_base_url: str
    storage_dir: Path
    max_concurrency: int
    queue_capacity: int
    job_timeout_seconds: int
    max_file_bytes: int
    max_storage_bytes: int
    retention_seconds: int
    max_jobs: int
    youtube_cookies_file: Path | None = None
    youtube_session_management_token: str | None = field(default=None, repr=False)
    youtube_session_write_dir: Path | None = None
    yt_dlp_command: tuple[str, ...] = (sys.executable, "-m", "yt_dlp")
    ffprobe_command: str = "ffprobe"

    @classmethod
    def from_env(cls) -> ImportApiConfig:
        api_key = os.environ.get("PARSEHUB_IMPORT_API_KEY", "")
        if not _header_safe_token(api_key):
            raise ValueError("PARSEHUB_IMPORT_API_KEY 必须设置为不含空白字符的非空值")
        bind = os.environ.get("PARSEHUB_IMPORT_BIND", "127.0.0.1").strip()
        port = _positive_int("PARSEHUB_IMPORT_PORT", 8765, maximum=65535)
        public_base_url = os.environ.get("PARSEHUB_IMPORT_PUBLIC_BASE_URL", f"http://{bind}:{port}").rstrip("/")
        parsed_public = urlparse(public_base_url)
        if parsed_public.scheme not in {"http", "https"} or not parsed_public.netloc:
            raise ValueError("PARSEHUB_IMPORT_PUBLIC_BASE_URL 必须是绝对 HTTP(S) URL")
        storage_dir = Path(os.environ.get("PARSEHUB_IMPORT_STORAGE_DIR", "./data/imports")).resolve()
        management_token = os.environ.get("PARSEHUB_IMPORT_YOUTUBE_SESSION_MANAGEMENT_TOKEN", "")
        if management_token:
            if not _header_safe_token(management_token):
                raise ValueError("PARSEHUB_IMPORT_YOUTUBE_SESSION_MANAGEMENT_TOKEN 不能包含空白字符")
            if hmac.compare_digest(management_token, api_key):
                raise ValueError("YouTube session 管理令牌必须不同于导入 API key")

        write_dir_value = os.environ.get("PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR", "").strip()
        write_dir = Path(write_dir_value).expanduser() if write_dir_value else None
        if management_token and write_dir is None:
            raise ValueError("启用 YouTube session 管理时必须设置 PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR")
        if management_token and write_dir is not None:
            try:
                directory_stat = write_dir.lstat()
            except OSError as exc:
                raise ValueError("PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR 必须是现有可写目录") from exc
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or stat.S_ISLNK(directory_stat.st_mode)
                or not os.access(write_dir, os.W_OK | os.X_OK)
            ):
                raise ValueError("PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR 必须是现有可写目录")
            if write_dir.is_symlink():
                raise ValueError("PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR 不能是符号链接")
            write_dir = write_dir.resolve()
        elif write_dir is not None:
            raise ValueError("PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR 仅在启用 session 管理时有效")

        cookies_value = os.environ.get("PARSEHUB_IMPORT_YOUTUBE_COOKIES_FILE", "").strip()
        cookies_file = Path(cookies_value).expanduser().resolve() if cookies_value else None
        if management_token and write_dir is not None:
            managed_cookie_file = write_dir / "youtube-cookies.txt"
            if cookies_file is None:
                cookies_file = managed_cookie_file
            elif cookies_file != managed_cookie_file:
                raise ValueError(
                    "PARSEHUB_IMPORT_YOUTUBE_COOKIES_FILE 必须指向 session 管理目录中的 youtube-cookies.txt"
                )
        if (
            cookies_file is not None
            and not os.path.lexists(cookies_file)
            and not (management_token and write_dir is not None and cookies_file == write_dir / "youtube-cookies.txt")
        ):
            raise ValueError("PARSEHUB_IMPORT_YOUTUBE_COOKIES_FILE 必须是可读的普通文件")
        if cookies_file is not None and os.path.lexists(cookies_file):
            if not cookies_file.is_file() or not os.access(cookies_file, os.R_OK):
                raise ValueError("PARSEHUB_IMPORT_YOUTUBE_COOKIES_FILE 必须是可读的普通文件")
        return cls(
            api_key=api_key,
            bind=bind,
            port=port,
            public_base_url=public_base_url,
            storage_dir=storage_dir,
            max_concurrency=_positive_int("PARSEHUB_IMPORT_MAX_CONCURRENCY", 1, maximum=4),
            queue_capacity=_positive_int("PARSEHUB_IMPORT_QUEUE_CAPACITY", 8, maximum=100),
            job_timeout_seconds=_positive_int("PARSEHUB_IMPORT_JOB_TIMEOUT_SECONDS", 1800),
            max_file_bytes=_positive_int("PARSEHUB_IMPORT_MAX_FILE_BYTES", 2 * 1024 * 1024 * 1024),
            max_storage_bytes=_positive_int("PARSEHUB_IMPORT_MAX_STORAGE_BYTES", 32 * 1024 * 1024 * 1024),
            retention_seconds=_positive_int("PARSEHUB_IMPORT_RETENTION_SECONDS", 7 * 24 * 60 * 60),
            max_jobs=_positive_int("PARSEHUB_IMPORT_MAX_JOBS", 100, maximum=10_000),
            youtube_cookies_file=cookies_file,
            youtube_session_management_token=management_token or None,
            youtube_session_write_dir=write_dir,
        )


__all__ = ["ImportApiConfig"]
