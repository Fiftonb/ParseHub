from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from ..parsers.base.ytdlp import run_ytdlp_download, run_ytdlp_json, terminate_process
from .config import ImportApiConfig
from .urls import YoutubeSource

_VIDEO_SUFFIXES = frozenset({".mp4", ".mkv", ".webm", ".mov"})
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_LOGIN_MARKERS = (
    "login_required",
    "sign in",
    "sign-in",
    "cookies",
    "confirm your age",
    "age-restricted",
    "not a bot",
    "requires authentication",
    "members-only",
    "private video",
)


class ImportFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message


class LoginRequiredFailure(ImportFailure):
    def __init__(self) -> None:
        super().__init__(
            "login_required",
            "该 YouTube 视频需要登录、年龄验证或反机器人验证。请由运维配置只读 Cookie 文件后重试。",
        )


@dataclass(frozen=True, slots=True)
class PreparedImport:
    video_path: Path
    cover_path: Path
    width: int
    height: int
    duration_seconds: float
    cover_width: int
    cover_height: int


class YoutubeImporter:
    def __init__(self, config: ImportApiConfig) -> None:
        self.config = config

    async def import_video(self, source: YoutubeSource, work_dir: Path) -> PreparedImport:
        deadline = time.monotonic() + self.config.job_timeout_seconds
        work_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="parsehub-youtube-cookie-") as cookie_dir:
            cookie_path = self._copy_cookies(Path(cookie_dir))
            metadata = await self._extract_metadata(source, cookie_path=cookie_path, deadline=deadline)
            self._validate_metadata(source, metadata)
            await self._download(metadata, work_dir, cookie_path=cookie_path, deadline=deadline)

        video_path = self._single_media_path(work_dir, _VIDEO_SUFFIXES, "视频")
        cover_path = self._single_media_path(work_dir, _IMAGE_SUFFIXES, "封面")
        if video_path.stat().st_size > self.config.max_file_bytes:
            raise ImportFailure("file_too_large", "下载的视频超过服务端配置的文件大小上限。")

        width, height, duration = await self._probe_video(video_path, deadline=deadline)
        if min(width, height) > 1080:
            raise ImportFailure("media_validation_failed", "下载视频超过 1080p 上限。")
        cover_width, cover_height = self._inspect_cover(cover_path)
        return PreparedImport(
            video_path=video_path,
            cover_path=cover_path,
            width=width,
            height=height,
            duration_seconds=duration,
            cover_width=cover_width,
            cover_height=cover_height,
        )

    async def _extract_metadata(
        self,
        source: YoutubeSource,
        *,
        cookie_path: Path | None,
        deadline: float,
    ) -> dict[str, Any]:
        args = [
            "--ignore-config",
            "--no-js-runtimes",
            "--js-runtimes",
            "node",
            "--no-remote-components",
            "--no-cache-dir",
            "--no-playlist",
            "--no-download",
            "--dump-single-json",
            "--quiet",
            "--no-warnings",
            "--socket-timeout",
            "20",
            "--retries",
            "3",
        ]
        try:
            return await run_ytdlp_json(
                source.canonical_url,
                args,
                cookie_file=cookie_path,
                timeout_seconds=self._remaining(deadline),
            )
        except TimeoutError as exc:
            raise ImportFailure("import_timeout", "导入超过服务端配置的运行时间上限。") from exc
        except RuntimeError as exc:
            raise self._classify_failure(str(exc), fallback_code="metadata_failed") from exc

    async def _download(
        self,
        metadata: dict[str, Any],
        work_dir: Path,
        *,
        cookie_path: Path | None,
        deadline: float,
    ) -> None:
        output_template = str(work_dir / "source.%(ext)s")
        args = [
            "--ignore-config",
            "--no-js-runtimes",
            "--js-runtimes",
            "node",
            "--no-remote-components",
            "--no-cache-dir",
            "--no-playlist",
            "--quiet",
            "--no-warnings",
            "--no-mtime",
            "--write-thumbnail",
            "--format",
            self._format_selector(metadata),
            "--format-sort",
            "res,fps,codec:h264,acodec:m4a",
            "--merge-output-format",
            "mp4",
            "--max-filesize",
            str(self.config.max_file_bytes),
            "--socket-timeout",
            "20",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            *self._cookie_args(cookie_path),
        ]
        try:
            await run_ytdlp_download(
                metadata,
                args,
                outtmpl=output_template,
                connections=4,
                timeout_seconds=self._remaining(deadline),
            )
        except TimeoutError as exc:
            raise ImportFailure("import_timeout", "导入超过服务端配置的运行时间上限。") from exc
        except RuntimeError as exc:
            raise self._classify_failure(str(exc), fallback_code="download_failed") from exc

    async def _probe_video(self, path: Path, *, deadline: float) -> tuple[int, int, float]:
        args = [
            self.config.ffprobe_command,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,duration:stream_disposition=attached_pic:format=duration",
            "-of",
            "json",
            str(path),
        ]
        remaining = self._remaining(deadline)
        if os.name == "posix":
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=remaining,
            )
        except TimeoutError as exc:
            await terminate_process(proc)
            raise ImportFailure("import_timeout", "导入超过服务端配置的运行时间上限。") from exc
        except asyncio.CancelledError:
            await terminate_process(proc)
            raise
        if proc.returncode:
            detail = stderr_bytes.decode("utf-8", errors="replace")
            raise self._classify_failure(detail, fallback_code="media_validation_failed")
        stdout = stdout_bytes.decode("utf-8", errors="replace")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise ImportFailure("media_validation_failed", "无法读取下载后视频的媒体信息。") from exc
        streams = payload.get("streams") if isinstance(payload, dict) else None
        if not isinstance(streams, list):
            raise ImportFailure("media_validation_failed", "下载后视频缺少媒体流。")

        video_streams = [
            stream
            for stream in streams
            if isinstance(stream, dict)
            and stream.get("codec_type") == "video"
            and not bool((stream.get("disposition") or {}).get("attached_pic"))
        ]
        has_audio = any(isinstance(stream, dict) and stream.get("codec_type") == "audio" for stream in streams)
        if len(video_streams) != 1 or not has_audio:
            raise ImportFailure("media_validation_failed", "下载文件必须包含一个视频流和一个音轨。")

        stream = video_streams[0]
        width = stream.get("width")
        height = stream.get("height")
        format_data = payload.get("format")
        duration_raw = (
            format_data.get("duration") if isinstance(format_data, dict) else None
        ) or stream.get("duration")
        if not isinstance(duration_raw, str | int | float):
            raise ImportFailure("media_validation_failed", "无法实测视频时长。")
        try:
            numeric_duration = float(duration_raw)
        except ValueError as exc:
            raise ImportFailure("media_validation_failed", "无法实测视频时长。") from exc
        if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
            raise ImportFailure("media_validation_failed", "无法实测视频宽高。")
        if numeric_duration <= 0:
            raise ImportFailure("media_validation_failed", "实测视频时长无效。")
        return width, height, round(numeric_duration, 3)

    def _copy_cookies(self, work_dir: Path) -> Path | None:
        source = self.config.youtube_cookies_file
        if source is None:
            return None
        target = work_dir / ".youtube-cookies.txt"
        lines = ["# Netscape HTTP Cookie File\n"]
        try:
            raw_lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
        except (OSError, UnicodeError) as exc:
            raise ImportFailure("cookie_file_invalid", "服务端 YouTube Cookie 文件不可读或格式无效。") from exc
        for raw_line in raw_lines:
            candidate = raw_line.removeprefix("#HttpOnly_")
            if candidate.startswith("#") or not candidate.strip():
                continue
            domain = candidate.split("\t", 1)[0].strip().lower().lstrip(".")
            if domain == "youtube.com" or domain.endswith(".youtube.com"):
                lines.append(raw_line)
        if len(lines) == 1:
            raise LoginRequiredFailure()
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.writelines(lines)
        return target

    @staticmethod
    def _cookie_args(cookie_path: Path | None) -> list[str]:
        if cookie_path is None:
            return []
        return ["--cookies", str(cookie_path)]

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ImportFailure("import_timeout", "导入超过服务端配置的运行时间上限。")
        return remaining

    @staticmethod
    def _classify_failure(detail: str, *, fallback_code: str) -> ImportFailure:
        normalized = re.sub(r"\s+", " ", detail).lower()
        if any(marker in normalized for marker in _LOGIN_MARKERS):
            return LoginRequiredFailure()
        if "file is larger than max-filesize" in normalized or "max filesize" in normalized:
            return ImportFailure("file_too_large", "YouTube 视频超过服务端配置的文件大小上限。")
        if fallback_code == "download_failed":
            return ImportFailure("download_failed", "下载 YouTube 视频或封面失败。")
        return ImportFailure("metadata_failed", "无法读取 YouTube 视频元数据，请确认视频公开且链接有效。")

    @staticmethod
    def _validate_metadata(source: YoutubeSource, metadata: dict[str, Any]) -> None:
        if metadata.get("_type") not in (None, "video"):
            raise ImportFailure("unsupported_youtube_item", "仅支持 YouTube 单视频。")
        if str(metadata.get("id") or "") != source.video_id:
            raise ImportFailure("metadata_failed", "YouTube 返回的视频与请求链接不一致。")
        availability = metadata.get("availability")
        if availability not in (None, "public"):
            raise LoginRequiredFailure()
        if metadata.get("live_status") in {"is_live", "is_upcoming", "was_live"}:
            raise ImportFailure("unsupported_youtube_item", "仅支持已结束并已固化发布的 YouTube 普通视频。")
        formats = metadata.get("formats")
        if not isinstance(formats, list):
            raise ImportFailure("media_unavailable", "YouTube 未返回可下载的媒体格式。")
        has_video = False
        has_audio = False
        for item in formats:
            if not isinstance(item, dict) or item.get("ext") == "mhtml":
                continue
            if "storyboard" in str(item.get("format_note") or "").lower():
                continue
            vcodec = item.get("vcodec")
            acodec = item.get("acodec")
            height = item.get("height")
            width = item.get("width")
            short_side = min(width, height) if isinstance(width, int) and isinstance(height, int) else None
            if vcodec not in (None, "none") and short_side is not None and 0 < short_side <= 1080:
                has_video = True
            if acodec not in (None, "none"):
                has_audio = True
            if has_video and has_audio:
                break
        if not has_video or not has_audio:
            raise ImportFailure("media_unavailable", "YouTube 未返回可用的有声视频格式。")

    @staticmethod
    def _format_selector(metadata: dict[str, Any]) -> str:
        width = metadata.get("width")
        height = metadata.get("height")
        axis = "width" if isinstance(width, int) and isinstance(height, int) and width < height else "height"
        return f"bv*[{axis}<=1080]+ba/b[{axis}<=1080]"

    @staticmethod
    def _single_media_path(root: Path, suffixes: frozenset[str], label: str) -> Path:
        matches = [
            path
            for path in root.iterdir()
            if path.is_file() and path.suffix.lower() in suffixes and path.stat().st_size > 0
        ]
        if len(matches) != 1:
            raise ImportFailure("media_validation_failed", f"yt-dlp 未生成唯一有效的{label}文件。")
        return matches[0]

    @staticmethod
    def _inspect_cover(path: Path) -> tuple[int, int]:
        try:
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                width, height = image.size
        except Exception as exc:
            raise ImportFailure("media_validation_failed", "YouTube 封面不是有效图片。") from exc
        if width <= 0 or height <= 0:
            raise ImportFailure("media_validation_failed", "YouTube 封面尺寸无效。")
        return width, height


__all__ = ["ImportFailure", "LoginRequiredFailure", "PreparedImport", "YoutubeImporter"]
