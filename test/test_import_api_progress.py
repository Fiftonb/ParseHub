import asyncio
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from PIL import Image

from parsehub.import_api.config import ImportApiConfig
from parsehub.import_api.downloader import (
    ImportDownloadProgressTracker,
    ImportFailure,
    PreparedImport,
    ProgressReporter,
    YoutubeImporter,
)
from parsehub.import_api.models import (
    DownloadStreamProgress,
    ImportProgress,
    ImportProgressStage,
    JobStatus,
)
from parsehub.import_api.server import ImportHttpServer
from parsehub.import_api.service import ImportService
from parsehub.import_api.storage import ImportStorage
from parsehub.import_api.urls import normalize_youtube_url
from parsehub.parsers.base.ytdlp import (
    PROGRESS_PREFIX,
    _parse_progress_line,
    _run_ytdlp_download,
)

VIDEO_ID = "SieRSKUSrmk"
CANONICAL_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
API_KEY = "progress-test-key"


def config_for(root: Path) -> ImportApiConfig:
    return ImportApiConfig(
        api_key=API_KEY,
        bind="127.0.0.1",
        port=0,
        public_base_url="http://127.0.0.1:8765",
        storage_dir=root,
        max_concurrency=1,
        queue_capacity=4,
        job_timeout_seconds=20,
        max_file_bytes=10 * 1024 * 1024,
        max_storage_bytes=100 * 1024 * 1024,
        retention_seconds=3600,
        max_jobs=20,
    )


@contextmanager
def running_server(config: ImportApiConfig, importer: Any):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((config.bind, 0))
        port = listener.getsockname()[1]
    config = replace(
        config,
        port=port,
        public_base_url=f"http://{config.bind}:{port}",
    )
    service = ImportService(config, importer=importer)
    server = ImportHttpServer((config.bind, config.port), service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", service
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        service.close(wait=True)


def request(
    url: str,
    *,
    method: str = "GET",
    payload: object | None = None,
) -> tuple[int, bytes]:
    body = None if payload is None else json.dumps(payload).encode()
    headers = {"Authorization": f"Bearer {API_KEY}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, method=method, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def wait_for_progress(
    base_url: str,
    job_id: str,
    *,
    status: JobStatus,
    stage: ImportProgressStage,
) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response_status, body = request(f"{base_url}/v1/imports/{job_id}")
        data = json.loads(body)
        if (
            response_status == 200
            and data["status"] == status.value
            and data["progress"]["stage"] == stage.value
        ):
            return data
        time.sleep(0.02)
    raise AssertionError(f"job did not reach {status.value}/{stage.value}")


class ReportingImporter:
    def __init__(self) -> None:
        self.downloading = threading.Event()
        self.processing = threading.Event()
        self.download_release = threading.Event()
        self.processing_release = threading.Event()

    async def import_video(
        self,
        source: Any,
        work_dir: Path,
        progress: ProgressReporter | None = None,
    ) -> PreparedImport:
        if progress:
            progress(ImportProgress(
                stage=ImportProgressStage.DOWNLOADING,
                downloaded_bytes=30,
                total_bytes=300,
                percent=10.0,
                streams=(
                    DownloadStreamProgress(
                        index=0,
                        downloaded_bytes=10,
                        total_bytes=100,
                        percent=10.0,
                    ),
                    DownloadStreamProgress(
                        index=1,
                        downloaded_bytes=20,
                        total_bytes=200,
                        percent=10.0,
                    ),
                ),
            ))
        self.downloading.set()
        await asyncio.to_thread(self.download_release.wait, 5)
        if progress:
            progress(ImportProgress(
                stage=ImportProgressStage.PROCESSING,
                downloaded_bytes=300,
                total_bytes=300,
                percent=100.0,
            ))
        self.processing.set()
        await asyncio.to_thread(self.processing_release.wait, 5)
        return self._write_result(work_dir)

    @staticmethod
    def _write_result(work_dir: Path) -> PreparedImport:
        video = work_dir / "source.mp4"
        cover = work_dir / "source.jpg"
        video.write_bytes(b"progress-video")
        Image.new("RGB", (32, 18), color=(20, 40, 60)).save(cover, format="JPEG")
        return PreparedImport(
            video_path=video,
            cover_path=cover,
            width=1920,
            height=1080,
            duration_seconds=12.5,
            cover_width=32,
            cover_height=18,
        )


class FailedProgressImporter:
    async def import_video(
        self,
        source: Any,
        work_dir: Path,
        progress: ProgressReporter | None = None,
    ) -> PreparedImport:
        if progress:
            progress(ImportProgress(
                stage=ImportProgressStage.DOWNLOADING,
                downloaded_bytes=25,
                total_bytes=100,
                percent=25.0,
                streams=(
                    DownloadStreamProgress(
                        index=0,
                        downloaded_bytes=25,
                        total_bytes=100,
                        percent=25.0,
                    ),
                ),
            ))
        raise ImportFailure("download_failed", "fixture failure")


class ProgressApiTest(unittest.TestCase):
    def test_post_and_status_progress_stages_are_persisted_without_sensitive_metadata(self) -> None:
        importer = ReportingImporter()
        with tempfile.TemporaryDirectory() as tmp, running_server(
            config_for(Path(tmp)),
            importer,
        ) as (base_url, _):
            status, body = request(
                f"{base_url}/v1/imports",
                method="POST",
                payload={"url": CANONICAL_URL},
            )
            self.assertEqual(status, 202)
            created = json.loads(body)
            self.assertEqual(created["status"], "queued")
            self.assertEqual(created["progress"], {
                "stage": "queued",
                "downloadedBytes": None,
                "totalBytes": None,
                "percent": None,
                "streams": [],
            })

            self.assertTrue(importer.downloading.wait(timeout=2))
            downloading = wait_for_progress(
                base_url,
                created["id"],
                status=JobStatus.DOWNLOADING,
                stage=ImportProgressStage.DOWNLOADING,
            )
            self.assertEqual(downloading["progress"]["downloadedBytes"], 30)
            self.assertEqual(downloading["progress"]["totalBytes"], 300)
            self.assertEqual(downloading["progress"]["percent"], 10.0)
            self.assertEqual(
                [stream["index"] for stream in downloading["progress"]["streams"]],
                [0, 1],
            )
            serialized = json.dumps(downloading["progress"])
            for forbidden in ("SieRSKUSrmk", "source", "youtube", "formatId"):
                self.assertNotIn(forbidden, serialized)

            importer.download_release.set()
            self.assertTrue(importer.processing.wait(timeout=2))
            processing = wait_for_progress(
                base_url,
                created["id"],
                status=JobStatus.DOWNLOADING,
                stage=ImportProgressStage.PROCESSING,
            )
            self.assertEqual(processing["progress"]["percent"], 100.0)
            importer.processing_release.set()
            completed = wait_for_progress(
                base_url,
                created["id"],
                status=JobStatus.SUCCEEDED,
                stage=ImportProgressStage.DONE,
            )
            self.assertEqual(completed["video"]["bytes"], 14)
            self.assertEqual(completed["progress"]["downloadedBytes"], 300)
            self.assertEqual(completed["progress"]["totalBytes"], 300)
            self.assertEqual(completed["progress"]["percent"], 100.0)

    def test_failed_progress_preserves_last_reliable_stream_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, running_server(
            config_for(Path(tmp)),
            FailedProgressImporter(),
        ) as (base_url, _):
            status, body = request(
                f"{base_url}/v1/imports",
                method="POST",
                payload={"url": CANONICAL_URL},
            )
            self.assertEqual(status, 202)
            failed = wait_for_progress(
                base_url,
                json.loads(body)["id"],
                status=JobStatus.FAILED,
                stage=ImportProgressStage.FAILED,
            )
            self.assertEqual(failed["progress"]["downloadedBytes"], 25)
            self.assertEqual(failed["progress"]["totalBytes"], 100)
            self.assertEqual(failed["progress"]["percent"], 25.0)
            self.assertEqual(failed["progress"]["streams"][0]["percent"], 25.0)


class ProgressTrackerTest(unittest.TestCase):
    def test_multi_stream_progress_aggregates_explicit_totals_and_never_resets_bytes(self) -> None:
        now = 0.0
        snapshots: list[ImportProgress] = []
        tracker = ImportDownloadProgressTracker(
            snapshots.append,
            expected_streams=2,
            min_interval_seconds=0.25,
            clock=lambda: now,
        )

        first = tracker.update({
            "status": "downloading",
            "format_id": "video",
            "downloaded_bytes": 100,
            "total_bytes": 1000,
        })
        self.assertEqual((first.downloaded_bytes, first.total_bytes, first.percent), (100, None, None))
        self.assertEqual(first.streams[0].percent, 10.0)

        now = 0.1
        second = tracker.update({
            "status": "downloading",
            "format_id": "audio",
            "downloaded_bytes": 50,
            "total_bytes": 500,
        })
        self.assertEqual((second.downloaded_bytes, second.total_bytes, second.percent), (150, 1500, 10.0))

        now = 0.2
        tracker.update({
            "status": "downloading",
            "format_id": "video",
            "downloaded_bytes": 10,
            "total_bytes": 1000,
        })
        self.assertEqual(snapshots[-1].streams[0].downloaded_bytes, 100)

        now = 0.3
        third = tracker.update({
            "status": "downloading",
            "format_id": "video",
            "downloaded_bytes": 600,
            "total_bytes": 1000,
        })
        self.assertEqual(third.streams[0].downloaded_bytes, 600)
        self.assertEqual(snapshots[-1].streams[0].downloaded_bytes, 100)

        now = 0.4
        fourth = tracker.update({
            "status": "finished",
            "format_id": "audio",
            "downloaded_bytes": 500,
            "total_bytes": 500,
        })
        self.assertEqual((fourth.downloaded_bytes, fourth.total_bytes, fourth.percent), (1100, 1500, 73.33))
        self.assertEqual(snapshots[-1].percent, 73.33)

    def test_unknown_total_is_null_but_finished_percent_is_reliable(self) -> None:
        snapshots: list[ImportProgress] = []
        tracker = ImportDownloadProgressTracker(
            snapshots.append,
            expected_streams=1,
            min_interval_seconds=0,
        )
        downloading = tracker.update({
            "status": "downloading",
            "format_id": "video",
            "downloaded_bytes": 250,
            "total_bytes": None,
        })
        self.assertEqual((downloading.total_bytes, downloading.percent), (None, None))
        self.assertEqual(downloading.streams[0].total_bytes, None)
        self.assertEqual(downloading.streams[0].percent, None)

        finished = tracker.update({
            "status": "finished",
            "format_id": "video",
            "downloaded_bytes": 250,
            "total_bytes": None,
        })
        self.assertEqual((finished.total_bytes, finished.percent), (None, 100.0))
        self.assertEqual(finished.streams[0].percent, 100.0)

    def test_successful_single_stream_fallback_finalizes_conservative_aggregate(self) -> None:
        snapshots: list[ImportProgress] = []
        tracker = ImportDownloadProgressTracker(
            snapshots.append,
            expected_streams=2,
            min_interval_seconds=0,
        )
        active = tracker.update({
            "status": "finished",
            "format_id": "muxed",
            "downloaded_bytes": 1000,
            "total_bytes": 1000,
        })
        self.assertEqual((active.total_bytes, active.percent), (None, None))
        self.assertEqual(active.streams[0].percent, 100.0)

        completed = tracker.finish()
        self.assertEqual((completed.total_bytes, completed.percent), (1000, 100.0))
        self.assertEqual(completed.streams[0].downloaded_bytes, 1000)

    def test_progress_parser_keeps_stream_identity_internal(self) -> None:
        line = (
            f"download:{PROGRESS_PREFIX}"
            "downloading\t100\t1000\tNA\t1\t10\tvideo-only"
        )
        self.assertEqual(_parse_progress_line(line), {
            "status": "downloading",
            "downloaded_bytes": 100,
            "total_bytes": 1000,
            "total_bytes_estimate": None,
            "fragment_index": 1,
            "fragment_count": 10,
            "format_id": "video-only",
        })


class OfflineImporterProgressTest(unittest.TestCase):
    def test_offline_fallback_reports_transfer_completion_before_processing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir = root / "work"
            work_dir.mkdir()
            snapshots: list[ImportProgress] = []
            importer = YoutubeImporter(config_for(root / "data"))

            async def fake_json(
                url: str,
                args: list[str],
                *,
                cookie_file: Path | None,
                timeout_seconds: float,
            ) -> dict[str, Any]:
                self.assertEqual(url, CANONICAL_URL)
                self.assertIsNone(cookie_file)
                self.assertGreater(timeout_seconds, 0)
                return {
                    "_type": "video",
                    "id": VIDEO_ID,
                    "availability": "public",
                    "width": 1280,
                    "height": 720,
                    "formats": [{
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "acodec": "mp4a",
                        "width": 1280,
                        "height": 720,
                    }],
                }

            async def fake_download(
                info_json: dict[str, Any],
                args: list[str],
                *,
                outtmpl: str,
                connections: int,
                timeout_seconds: float,
                progress_hook: Any = None,
            ) -> None:
                self.assertEqual(info_json["id"], VIDEO_ID)
                self.assertEqual(connections, 4)
                self.assertGreater(timeout_seconds, 0)
                assert progress_hook is not None
                progress_hook({
                    "status": "finished",
                    "format_id": "muxed-fallback",
                    "downloaded_bytes": 1000,
                    "total_bytes": 1000,
                })
                video = Path(outtmpl.replace("%(ext)s", "mp4"))
                video.write_bytes(b"offline-video")
                Image.new("RGB", (16, 9)).save(video.with_suffix(".jpg"), format="JPEG")

            with (
                patch.object(importer, "_probe_video", new=AsyncMock(return_value=(1280, 720, 10.0))),
                patch("parsehub.import_api.downloader.run_ytdlp_json", side_effect=fake_json),
                patch("parsehub.import_api.downloader.run_ytdlp_download", side_effect=fake_download),
            ):
                result = asyncio.run(importer.import_video(
                    normalize_youtube_url(CANONICAL_URL),
                    work_dir,
                    snapshots.append,
                ))

            self.assertEqual(result.width, 1280)
            stages = [snapshot.stage for snapshot in snapshots]
            self.assertEqual(stages, [
                ImportProgressStage.METADATA,
                ImportProgressStage.DOWNLOADING,
                ImportProgressStage.DOWNLOADING,
                ImportProgressStage.DOWNLOADING,
                ImportProgressStage.PROCESSING,
            ])
            self.assertEqual(
                (snapshots[-2].total_bytes, snapshots[-2].percent),
                (1000, 100.0),
            )
            self.assertEqual(snapshots[-1].stage, ImportProgressStage.PROCESSING)


class YtDlpProgressHookCleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_progress_hook_failure_terminates_download_process(self) -> None:
        class FakeReader:
            def __init__(self, line: bytes) -> None:
                self.line = line
                self.read = False

            async def readline(self) -> bytes:
                if self.read:
                    return b""
                self.read = True
                return self.line

        class FakeProcess:
            def __init__(self) -> None:
                progress_line = (
                    f"download:{PROGRESS_PREFIX}"
                    "downloading\t10\t100\tNA\t1\t10\tvideo\n"
                ).encode()
                self.stdout = FakeReader(progress_line)
                self.stderr = FakeReader(b"")
                self.returncode: int | None = None
                self.released = asyncio.Event()

            async def wait(self) -> int:
                await self.released.wait()
                return self.returncode or 0

        proc = FakeProcess()

        async def terminate(fake_proc: FakeProcess) -> None:
            fake_proc.returncode = -15
            fake_proc.released.set()

        def failing_progress_hook(data: dict[str, Any]) -> None:
            raise RuntimeError("fixture progress persistence failure")

        with (
            patch(
                "parsehub.parsers.base.ytdlp.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=proc),
            ),
            patch(
                "parsehub.parsers.base.ytdlp.terminate_process",
                side_effect=terminate,
            ) as terminate_mock,
            self.assertRaisesRegex(RuntimeError, "progress persistence failure"),
        ):
            await _run_ytdlp_download(
                {},
                [],
                outtmpl="/tmp/unused.%(ext)s",
                connections=1,
                progress_hook=failing_progress_hook,
            )

        terminate_mock.assert_awaited_once_with(proc)


class LegacyProgressManifestTest(unittest.TestCase):
    def test_manifest_without_progress_remains_readable_and_gets_derived_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = ImportStorage(
                root,
                max_jobs=20,
                retention_seconds=3600,
                max_file_bytes=1024,
                max_storage_bytes=100 * 1024,
            )
            job = storage.create_queued(
                "123e4567-e89b-12d3-a456-426614174000",
                CANONICAL_URL,
                VIDEO_ID,
            )
            manifest = root / job.id / "manifest.json"
            legacy = json.loads(manifest.read_text(encoding="utf-8"))
            legacy.pop("progress")
            manifest.write_text(json.dumps(legacy), encoding="utf-8")

            restored = storage.get(job.id)
            self.assertEqual(restored.progress, None)
            self.assertEqual(
                restored.to_public("http://127.0.0.1:8765")["progress"]["stage"],
                "queued",
            )
            storage.update_status(job.id, JobStatus.DOWNLOADING)
            persisted = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(persisted["progress"]["stage"], "metadata")

    def test_source_url_normalization_stays_outside_progress_payload(self) -> None:
        progress = ImportProgress(
            stage=ImportProgressStage.DOWNLOADING,
            downloaded_bytes=1,
            total_bytes=None,
            percent=None,
        )
        self.assertIn(normalize_youtube_url(CANONICAL_URL).canonical_url, CANONICAL_URL)
        self.assertEqual(set(progress.to_dict()), {
            "stage",
            "downloadedBytes",
            "totalBytes",
            "percent",
            "streams",
        })


if __name__ == "__main__":
    unittest.main()
