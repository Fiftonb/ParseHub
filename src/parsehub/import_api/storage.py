from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from .models import (
    TERMINAL_STATUSES,
    CoverAsset,
    ImportJob,
    ImportProgress,
    ImportProgressStage,
    JobError,
    JobStatus,
    VideoAsset,
)


class JobNotFound(LookupError):
    pass


class JobExpired(LookupError):
    pass


class StorageFullError(RuntimeError):
    pass


class ImportStorage:
    def __init__(
        self,
        root: Path,
        *,
        max_jobs: int,
        retention_seconds: int,
        max_file_bytes: int,
        max_storage_bytes: int,
    ) -> None:
        self.root = root
        self.max_jobs = max_jobs
        self.retention_seconds = retention_seconds
        self.max_file_bytes = max_file_bytes
        self.max_storage_bytes = max_storage_bytes
        self.work_root = root / ".work"
        self._lock = threading.RLock()
        self._reserved_bytes: dict[str, int] = {}
        self.root.mkdir(parents=True, exist_ok=True)
        self.work_root.mkdir(parents=True, exist_ok=True)
        self._clear_work_root()

    def reserve_capacity(self, job_id: str, byte_count: int) -> None:
        with self._lock:
            self.prune()
            if self._effective_usage_locked() + byte_count > self.max_storage_bytes:
                raise StorageFullError(job_id)
            self._reserved_bytes[job_id] = byte_count

    def release_capacity(self, job_id: str) -> None:
        with self._lock:
            self._reserved_bytes.pop(job_id, None)

    def create_queued(self, job_id: str, source_url: str, video_id: str) -> ImportJob:
        now = datetime.now(UTC)
        job = ImportJob(
            id=job_id,
            source_url=source_url,
            video_id=video_id,
            status=JobStatus.QUEUED,
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
            expires_at=(now + timedelta(seconds=self.retention_seconds)).isoformat(),
            progress=ImportProgress(
                stage=ImportProgressStage.QUEUED,
                downloaded_bytes=None,
                total_bytes=None,
                percent=None,
            ),
        )
        with self._lock:
            self._job_dir(job_id).mkdir(parents=False, exist_ok=False)
            self._write(job)
            self.prune()
        return job

    def get(self, job_id: str) -> ImportJob:
        with self._lock:
            job = self._read(job_id)
            if self._is_expired(job):
                self._delete(job_id)
                raise JobExpired(job_id)
            return job

    def update_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        error: JobError | None = None,
        progress: ImportProgress | None = None,
    ) -> ImportJob:
        with self._lock:
            job = self._read(job_id)
            job.status = status
            job.updated_at = datetime.now(UTC).isoformat()
            job.expires_at = self._expiry_iso()
            job.error = error
            if progress is not None:
                job.progress = progress
            else:
                stage = {
                    JobStatus.QUEUED: ImportProgressStage.QUEUED,
                    JobStatus.DOWNLOADING: ImportProgressStage.METADATA,
                    JobStatus.PROCESSING: ImportProgressStage.PROCESSING,
                    JobStatus.SUCCEEDED: ImportProgressStage.DONE,
                    JobStatus.FAILED: ImportProgressStage.FAILED,
                }[status]
                job.progress = job.effective_progress.with_stage(stage)
            self._write(job)
            return job

    def update_progress(self, job_id: str, progress: ImportProgress) -> ImportJob:
        with self._lock:
            job = self._read(job_id)
            if job.status in TERMINAL_STATUSES or job.progress == progress:
                return job
            job.progress = progress
            job.updated_at = datetime.now(UTC).isoformat()
            job.expires_at = self._expiry_iso()
            self._write(job)
            return job

    def save_success(
        self,
        job_id: str,
        *,
        video_path: Path,
        cover_path: Path,
        width: int,
        height: int,
        duration_seconds: float,
        cover_width: int,
        cover_height: int,
    ) -> ImportJob:
        with self._lock:
            job = self._read(job_id)
            job_dir = self._job_dir(job_id)
            video_target = job_dir / f"video{video_path.suffix.lower()}"
            cover_target = job_dir / f"cover{cover_path.suffix.lower()}"
            try:
                self._validate_result_file(video_path)
                self._validate_result_file(cover_path)
                os.replace(video_path, video_target)
                os.replace(cover_path, cover_target)
                job.video = VideoAsset(
                    filename=video_target.name,
                    byte_size=video_target.stat().st_size,
                    width=width,
                    height=height,
                    duration_seconds=duration_seconds,
                )
                job.cover = CoverAsset(
                    filename=cover_target.name,
                    byte_size=cover_target.stat().st_size,
                    width=cover_width,
                    height=cover_height,
                )
                job.status = JobStatus.SUCCEEDED
                job.progress = job.effective_progress.with_stage(
                    ImportProgressStage.DONE,
                )
                job.updated_at = datetime.now(UTC).isoformat()
                job.expires_at = self._expiry_iso()
                job.error = None
                self._write(job)
            except BaseException:
                video_target.unlink(missing_ok=True)
                cover_target.unlink(missing_ok=True)
                raise
            return job

    def asset_path(self, job: ImportJob, kind: str) -> Path:
        if kind == "video" and job.video is not None:
            filename = job.video.filename
        elif kind == "cover" and job.cover is not None:
            filename = job.cover.filename
        else:
            raise JobNotFound(job.id)
        if Path(filename).name != filename:
            raise RuntimeError("job manifest contains an unsafe asset filename")
        path = self._job_dir(job.id) / filename
        if not path.is_file():
            raise JobNotFound(job.id)
        return path

    def recover_interrupted(self) -> int:
        recovered = 0
        with self._lock:
            for manifest in self.root.glob("*/manifest.json"):
                try:
                    job = ImportJob.from_storage(self._load_json(manifest))
                except Exception as exc:
                    raise RuntimeError(f"无法读取任务清单: {manifest}") from exc
                if job.status not in TERMINAL_STATUSES:
                    job.status = JobStatus.FAILED
                    job.updated_at = datetime.now(UTC).isoformat()
                    job.expires_at = self._expiry_iso()
                    job.error = JobError(
                        code="import_interrupted",
                        message="服务重启前任务未完成，请重新提交导入。",
                    )
                    job.progress = job.effective_progress.with_stage(
                        ImportProgressStage.FAILED,
                    )
                    self._write(job)
                    recovered += 1
            self._clear_work_root()
            self.prune()
        return recovered

    def prune(self) -> None:
        with self._lock:
            jobs: list[ImportJob] = []
            for manifest in self.root.glob("*/manifest.json"):
                try:
                    jobs.append(ImportJob.from_storage(self._load_json(manifest)))
                except Exception as exc:
                    raise RuntimeError(f"无法读取任务清单: {manifest}") from exc

            now = datetime.now(UTC)
            terminal = [job for job in jobs if job.status in TERMINAL_STATUSES]
            for job in terminal:
                if self._is_expired(job, now=now):
                    self._delete(job.id)
                    jobs.remove(job)

            terminal = [job for job in jobs if job.status in TERMINAL_STATUSES]
            if len(jobs) > self.max_jobs:
                remove_count = len(jobs) - self.max_jobs
                terminal.sort(key=lambda item: item.updated_at)
                for job in terminal[:remove_count]:
                    self._delete(job.id)

    def work_dir(self, job_id: str) -> Path:
        path = self.work_root / job_id
        path.mkdir(parents=False, exist_ok=False)
        return path

    def cleanup_work_dir(self, job_id: str) -> None:
        shutil.rmtree(self.work_root / job_id, ignore_errors=True)

    def _job_dir(self, job_id: str) -> Path:
        try:
            normalized = str(UUID(job_id))
        except ValueError as exc:
            raise JobNotFound(job_id) from exc
        if normalized != job_id:
            raise JobNotFound(job_id)
        return self.root / job_id

    def _read(self, job_id: str) -> ImportJob:
        manifest = self._job_dir(job_id) / "manifest.json"
        if not manifest.is_file():
            raise JobNotFound(job_id)
        try:
            return ImportJob.from_storage(self._load_json(manifest))
        except Exception as exc:
            raise RuntimeError(f"任务清单损坏: {manifest}") from exc

    def _write(self, job: ImportJob) -> None:
        target = self._job_dir(job.id) / "manifest.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".manifest.", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(job.to_storage(), stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, target)
        finally:
            Path(temp_name).unlink(missing_ok=True)

    @staticmethod
    def _load_json(path: Path) -> Any:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)

    def _delete(self, job_id: str) -> None:
        shutil.rmtree(self._job_dir(job_id), ignore_errors=True)

    def _clear_work_root(self) -> None:
        for path in self.work_root.iterdir():
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)

    def _validate_result_file(self, path: Path) -> None:
        if not path.is_file() or path.stat().st_size <= 0:
            raise RuntimeError("下载后端未生成有效媒体文件")
        if path.stat().st_size > self.max_file_bytes:
            raise RuntimeError("媒体文件超过配置的大小上限")

    def _is_expired(self, job: ImportJob, *, now: datetime | None = None) -> bool:
        return datetime.fromisoformat(job.expires_at) <= (now or datetime.now(UTC))

    def _expiry_iso(self) -> str:
        return (datetime.now(UTC) + timedelta(seconds=self.retention_seconds)).isoformat()

    def _effective_usage_locked(self) -> int:
        used = self._tree_size(self.root)
        pending = sum(
            max(reserved - self._tree_size(self.work_root / job_id), 0)
            for job_id, reserved in self._reserved_bytes.items()
        )
        return used + pending

    @classmethod
    def _tree_size(cls, root: Path) -> int:
        total = 0
        if not root.exists():
            return total
        for path in root.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except FileNotFoundError:
                continue
        return total


__all__ = ["ImportStorage", "JobExpired", "JobNotFound", "StorageFullError"]
