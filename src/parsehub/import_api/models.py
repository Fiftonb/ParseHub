from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class JobStatus(StrEnum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


TERMINAL_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED})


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
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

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
        )


__all__ = [
    "CoverAsset",
    "ImportJob",
    "JobError",
    "JobStatus",
    "TERMINAL_STATUSES",
    "VideoAsset",
]
