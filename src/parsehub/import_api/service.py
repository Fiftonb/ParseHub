from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .config import ImportApiConfig
from .downloader import (
    ImportFailure,
    PreparedImport,
    ProgressReporter,
    YoutubeImporter,
)
from .models import ImportJob, ImportProgress, ImportProgressStage, JobError, JobStatus
from .storage import ImportStorage, JobNotFound, StorageFullError
from .urls import YoutubeSource, normalize_youtube_url


class Importer(Protocol):
    async def import_video(
        self,
        source: YoutubeSource,
        work_dir: Path,
        progress: ProgressReporter | None = None,
    ) -> PreparedImport: ...


class QueueFullError(RuntimeError):
    pass


class ImportService:
    def __init__(self, config: ImportApiConfig, *, importer: Importer | None = None) -> None:
        self.config = config
        self.storage = ImportStorage(
            config.storage_dir,
            max_jobs=config.max_jobs,
            retention_seconds=config.retention_seconds,
            max_file_bytes=config.max_file_bytes,
            max_storage_bytes=config.max_storage_bytes,
        )
        self.importer = importer or YoutubeImporter(config)
        self._executor = ThreadPoolExecutor(
            max_workers=config.max_concurrency,
            thread_name_prefix="parsehub-import",
        )
        self._active: set[str] = set()
        self._futures: dict[str, Future[None]] = {}
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self.storage.recover_interrupted()

    def submit(self, value: str) -> ImportJob:
        source = normalize_youtube_url(value)
        with self._lock:
            if len(self._active) >= self.config.queue_capacity:
                raise QueueFullError("import queue is full")
            job_id = str(uuid4())
            try:
                self.storage.reserve_capacity(job_id, self.config.max_file_bytes * 2)
                job = self.storage.create_queued(job_id, source.canonical_url, source.video_id)
            except BaseException:
                self.storage.release_capacity(job_id)
                raise
            self._active.add(job_id)
            try:
                future = self._executor.submit(self._run_job, job_id, source)
            except BaseException:
                self._active.discard(job_id)
                self._fail(job_id, "internal_error", "无法启动导入任务，请稍后重新提交。")
                self._idle.notify_all()
                raise
            self._futures[job_id] = future
        return job

    def get(self, job_id: str) -> ImportJob:
        return self.storage.get(job_id)

    def asset_path(self, job_id: str, kind: str) -> Path:
        return self.storage.asset_path(self.get(job_id), kind)

    def public(self, job_id: str) -> dict[str, object]:
        return self.get(job_id).to_public(self.config.public_base_url)

    def wait_for_idle(self, timeout: float) -> bool:
        with self._idle:
            return self._idle.wait_for(lambda: not self._active, timeout=timeout)

    def close(self, *, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def _run_job(self, job_id: str, source: YoutubeSource) -> None:
        work_dir: Path | None = None
        try:
            self.storage.update_status(
                job_id,
                JobStatus.DOWNLOADING,
                progress=ImportProgress(
                    stage=ImportProgressStage.METADATA,
                    downloaded_bytes=None,
                    total_bytes=None,
                    percent=None,
                ),
            )
            work_dir = self.storage.work_dir(job_id)

            def report_progress(progress: ImportProgress) -> None:
                self.storage.update_progress(job_id, progress)

            result = asyncio.run(self.importer.import_video(
                source,
                work_dir,
                progress=report_progress,
            ))
            self.storage.update_status(job_id, JobStatus.PROCESSING)
            self.storage.save_success(
                job_id,
                video_path=result.video_path,
                cover_path=result.cover_path,
                width=result.width,
                height=result.height,
                duration_seconds=result.duration_seconds,
                cover_width=result.cover_width,
                cover_height=result.cover_height,
            )
        except ImportFailure as exc:
            self._fail(job_id, exc.code, exc.public_message)
        except JobNotFound:
            pass
        except Exception:
            self._fail(
                job_id,
                "internal_error",
                "导入处理失败，请稍后重新提交。",
            )
        finally:
            if work_dir is not None:
                self.storage.cleanup_work_dir(job_id)
            self.storage.release_capacity(job_id)
            with self._lock:
                self._active.discard(job_id)
                self._futures.pop(job_id, None)
                self._idle.notify_all()

    def _fail(self, job_id: str, code: str, message: str) -> None:
        try:
            self.storage.update_status(
                job_id,
                JobStatus.FAILED,
                error=JobError(code=code, message=message),
            )
        except JobNotFound:
            return


__all__ = ["ImportService", "QueueFullError", "StorageFullError"]
