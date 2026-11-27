from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Self


class JobStatus(StrEnum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


TERMINAL_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED})


class ImportProgressStage(StrEnum):
    QUEUED = "queued"
    METADATA = "metadata"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class DownloadStreamProgress:
    index: int
    downloaded_bytes: int
    total_bytes: int | None
    percent: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "downloadedBytes": self.downloaded_bytes,
            "totalBytes": self.total_bytes,
            "percent": self.percent,
        }

    @classmethod
    def from_dict(cls, value: object) -> Self | None:
        if not isinstance(value, dict):
            return None
        index = value.get("index")
        downloaded_bytes = value.get("downloadedBytes")
        total_bytes = value.get("totalBytes")
        percent = value.get("percent")
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
            or not isinstance(downloaded_bytes, int)
            or isinstance(downloaded_bytes, bool)
            or downloaded_bytes < 0
            or (
                total_bytes is not None
                and (
                    not isinstance(total_bytes, int)
                    or isinstance(total_bytes, bool)
                    or total_bytes <= 0
                )
            )
            or (
                percent is not None
                and (
                    not isinstance(percent, int | float)
                    or isinstance(percent, bool)
                    or not 0 <= float(percent) <= 100
                )
            )
        ):
            return None
        return cls(
            index=index,
            downloaded_bytes=downloaded_bytes,
            total_bytes=total_bytes,
            percent=None if percent is None else round(float(percent), 2),
        )


@dataclass(frozen=True, slots=True)
class ImportProgress:
    stage: ImportProgressStage
    downloaded_bytes: int | None
    total_bytes: int | None
    percent: float | None
    streams: tuple[DownloadStreamProgress, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "downloadedBytes": self.downloaded_bytes,
            "totalBytes": self.total_bytes,
            "percent": self.percent,
            "streams": [stream.to_dict() for stream in self.streams],
        }

    def with_stage(self, stage: ImportProgressStage) -> ImportProgress:
        return ImportProgress(
            stage=stage,
            downloaded_bytes=self.downloaded_bytes,
            total_bytes=self.total_bytes,
            percent=self.percent,
            streams=self.streams,
        )

    @classmethod
    def for_status(cls, status: JobStatus) -> Self:
        stage = {
            JobStatus.QUEUED: ImportProgressStage.QUEUED,
            JobStatus.DOWNLOADING: ImportProgressStage.METADATA,
            JobStatus.PROCESSING: ImportProgressStage.PROCESSING,
            JobStatus.SUCCEEDED: ImportProgressStage.DONE,
            JobStatus.FAILED: ImportProgressStage.FAILED,
        }[status]
        return cls(
            stage=stage,
            downloaded_bytes=None,
            total_bytes=None,
            percent=None,
        )

    @classmethod
    def from_dict(cls, value: object) -> Self | None:
        if not isinstance(value, dict):
            return None
        stage_value = value.get("stage")
        if not isinstance(stage_value, str):
            return None
        try:
            stage = ImportProgressStage(stage_value)
        except (TypeError, ValueError):
            return None
        downloaded_bytes = value.get("downloadedBytes")
        total_bytes = value.get("totalBytes")
        percent = value.get("percent")
        raw_streams = value.get("streams", [])
        if (
            (
                downloaded_bytes is not None
                and (
                    not isinstance(downloaded_bytes, int)
                    or isinstance(downloaded_bytes, bool)
                    or downloaded_bytes < 0
                )
            )
            or (
                total_bytes is not None
                and (
                    not isinstance(total_bytes, int)
                    or isinstance(total_bytes, bool)
                    or total_bytes <= 0
                )
            )
            or (
                percent is not None
                and (
                    not isinstance(percent, int | float)
                    or isinstance(percent, bool)
                    or not 0 <= float(percent) <= 100
                )
            )
            or not isinstance(raw_streams, list)
        ):
            return None
        streams: list[DownloadStreamProgress] = []
        for raw_stream in raw_streams:
            stream = DownloadStreamProgress.from_dict(raw_stream)
            if stream is None or stream.index != len(streams):
                return None
            streams.append(stream)
        return cls(
            stage=stage,
            downloaded_bytes=downloaded_bytes,
            total_bytes=total_bytes,
            percent=None if percent is None else round(float(percent), 2),
            streams=tuple(streams),
        )


@dataclass(frozen=True, slots=True)
class JobError:
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}

    @classmethod
    def from_dict(cls, value: object) -> JobError | None:
        if not isinstance(value, dict):
            return None
        code = value.get("code")
        message = value.get("message")
        if not isinstance(code, str) or not isinstance(message, str):
            return None
        return cls(code=code, message=message)


@dataclass(frozen=True, slots=True)
class VideoAsset:
    filename: str
    byte_size: int
    width: int
    height: int
    duration_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "byteSize": self.byte_size,
            "width": self.width,
            "height": self.height,
            "durationSeconds": self.duration_seconds,
        }

    @classmethod
    def from_dict(cls, value: object) -> VideoAsset | None:
        if not isinstance(value, dict):
            return None
        filename = value.get("filename")
        byte_size = value.get("byteSize")
        width = value.get("width")
        height = value.get("height")
        duration = value.get("durationSeconds")
        if (
            not isinstance(filename, str)
            or not isinstance(byte_size, int)
            or not isinstance(width, int)
            or not isinstance(height, int)
            or not isinstance(duration, int | float)
        ):
            return None
        return cls(
            filename=filename,
            byte_size=byte_size,
            width=width,
            height=height,
            duration_seconds=float(duration),
        )


@dataclass(frozen=True, slots=True)
class CoverAsset:
    filename: str
    byte_size: int
    width: int
    height: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "byteSize": self.byte_size,
            "width": self.width,
            "height": self.height,
        }

    @classmethod
    def from_dict(cls, value: object) -> CoverAsset | None:
        if not isinstance(value, dict):
            return None
        filename = value.get("filename")
        byte_size = value.get("byteSize")
        width = value.get("width")
        height = value.get("height")
        if (
            not isinstance(filename, str)
            or not isinstance(byte_size, int)
            or not isinstance(width, int)
            or not isinstance(height, int)
        ):
            return None
        return cls(
            filename=filename,
            byte_size=byte_size,
            width=width,
            height=height,
        )


@dataclass(slots=True)
class ImportJob:
    id: str
    source_url: str
    video_id: str
    status: JobStatus
    created_at: str
    updated_at: str
    expires_at: str
    video: VideoAsset | None = None
    cover: CoverAsset | None = None
    error: JobError | None = None
    progress: ImportProgress | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def effective_progress(self) -> ImportProgress:
        return self.progress or ImportProgress.for_status(self.status)

    def to_storage(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "sourceUrl": self.source_url,
            "videoId": self.video_id,
            "status": self.status.value,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "expiresAt": self.expires_at,
            "video": None if self.video is None else self.video.to_dict(),
            "cover": None if self.cover is None else self.cover.to_dict(),
            "error": None if self.error is None else self.error.to_dict(),
            "progress": self.effective_progress.to_dict(),
        }

    def to_public(self, public_base_url: str) -> dict[str, Any]:
        base = public_base_url.rstrip("/")
        data: dict[str, Any] = {
            "id": self.id,
            "status": self.status.value,
            "sourceUrl": self.source_url,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "expiresAt": self.expires_at,
            "statusUrl": f"{base}/v1/imports/{self.id}",
            "video": None,
            "cover": None,
            "error": None if self.error is None else self.error.to_dict(),
            "progress": self.effective_progress.to_dict(),
        }
        if self.video is not None:
            data["video"] = {
                "url": f"{base}/v1/imports/{self.id}/video",
                "bytes": self.video.byte_size,
                "width": self.video.width,
                "height": self.video.height,
                "durationSeconds": self.video.duration_seconds,
            }
        if self.cover is not None:
            data["cover"] = {
                "url": f"{base}/v1/imports/{self.id}/cover",
                "bytes": self.cover.byte_size,
                "width": self.cover.width,
                "height": self.cover.height,
            }
        return data

    @classmethod
    def from_storage(cls, value: object) -> ImportJob:
        if not isinstance(value, dict):
            raise ValueError("job manifest must be an object")
        job_id = value.get("id")
        source_url = value.get("sourceUrl")
        video_id = value.get("videoId")
        status = value.get("status")
        created_at = value.get("createdAt")
        updated_at = value.get("updatedAt")
        expires_at = value.get("expiresAt")
        if (
            not isinstance(job_id, str)
            or not isinstance(source_url, str)
            or not isinstance(video_id, str)
            or not isinstance(status, str)
            or not isinstance(created_at, str)
            or not isinstance(updated_at, str)
            or not isinstance(expires_at, str)
        ):
            raise ValueError("job manifest has invalid identity fields")
        return cls(
            id=job_id,
            source_url=source_url,
            video_id=video_id,
            status=JobStatus(status),
            created_at=created_at,
            updated_at=updated_at,
            expires_at=expires_at,
            video=VideoAsset.from_dict(value.get("video")),
            cover=CoverAsset.from_dict(value.get("cover")),
            error=JobError.from_dict(value.get("error")),
            progress=ImportProgress.from_dict(value.get("progress")),
        )


__all__ = [
    "CoverAsset",
    "DownloadStreamProgress",
    "ImportJob",
    "ImportProgress",
    "ImportProgressStage",
    "JobError",
    "JobStatus",
    "TERMINAL_STATUSES",
    "VideoAsset",
]
