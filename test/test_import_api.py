import asyncio
import http.client
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, call, patch

from PIL import Image
from yt_dlp import YoutubeDL

from parsehub.import_api.config import ImportApiConfig
from parsehub.import_api.downloader import ImportFailure, LoginRequiredFailure, PreparedImport, YoutubeImporter
from parsehub.import_api.models import JobStatus
from parsehub.import_api.server import ImportHttpServer
from parsehub.import_api.service import ImportService, QueueFullError
from parsehub.import_api.storage import ImportStorage, StorageFullError
from parsehub.import_api.urls import InvalidYoutubeUrl, normalize_youtube_url

VIDEO_ID = "SieRSKUSrmk"
CANONICAL_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
API_KEY = "test-api-key"


def config_for(root: Path, **overrides: Any) -> ImportApiConfig:
    values = {
        "api_key": API_KEY,
        "bind": "127.0.0.1",
        "port": 0,
        "public_base_url": "http://127.0.0.1:8765",
        "storage_dir": root,
        "max_concurrency": 1,
        "queue_capacity": 4,
        "job_timeout_seconds": 20,
        "max_file_bytes": 10 * 1024 * 1024,
        "max_storage_bytes": 100 * 1024 * 1024,
        "retention_seconds": 3600,
        "max_jobs": 20,
    }
    values.update(overrides)
    return ImportApiConfig(**values)


class FakeImporter:
    async def import_video(
        self,
        source: Any,
        work_dir: Path,
        progress: Any = None,
    ) -> PreparedImport:
        video = work_dir / "source.mp4"
        cover = work_dir / "source.jpg"
        video.write_bytes(b"fake-video-bytes")
        image = Image.new("RGB", (32, 18), color=(20, 40, 60))
        image.save(cover, format="JPEG")
        return PreparedImport(
            video_path=video,
            cover_path=cover,
            width=1920,
            height=1080,
            duration_seconds=125.25,
            cover_width=32,
            cover_height=18,
        )


class LoginRequiredImporter:
    async def import_video(
        self,
        source: Any,
        work_dir: Path,
        progress: Any = None,
    ) -> PreparedImport:
        raise LoginRequiredFailure()


class BlockingImporter(FakeImporter):
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    async def import_video(
        self,
        source: Any,
        work_dir: Path,
        progress: Any = None,
    ) -> PreparedImport:
        self.started.set()
        await asyncio.to_thread(self.release.wait, 5)
        return await super().import_video(source, work_dir)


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
    headers: dict[str, str] | None = None,
    authenticate: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    body = None if payload is None else json.dumps(payload).encode()
    request_headers = dict(headers or {})
    if authenticate:
        request_headers.setdefault("Authorization", f"Bearer {API_KEY}")
    if payload is not None:
        request_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, method=method, data=body, headers=request_headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def wait_for_status(base_url: str, job_id: str, expected: JobStatus) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, _, body = request(f"{base_url}/v1/imports/{job_id}")
        data = json.loads(body)
        if status == 200 and data["status"] == expected.value:
            return data
        time.sleep(0.02)
    raise AssertionError(f"job did not reach {expected}")


class YoutubeUrlTest(unittest.TestCase):
    def test_normalizes_supported_single_video_urls(self) -> None:
        values = [
            CANONICAL_URL,
            f"https://youtube.com/watch?v={VIDEO_ID}&t=12",
            f"https://m.youtube.com/watch?v={VIDEO_ID}",
            f"https://music.youtube.com/watch?v={VIDEO_ID}&list=RDMM{VIDEO_ID}",
            f"https://youtu.be/{VIDEO_ID}?si=share",
            f"https://www.youtube.com/shorts/{VIDEO_ID}",
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(normalize_youtube_url(value).canonical_url, CANONICAL_URL)

    def test_rejects_non_youtube_playlists_live_and_ambiguous_urls(self) -> None:
        values = [
            f"http://www.youtube.com/watch?v={VIDEO_ID}",
            "https://example.com/watch?v=abc",
            "https://www.youtube.com/playlist?list=PL123",
            "https://www.youtube.com/@channel",
            f"https://www.youtube.com/live/{VIDEO_ID}",
            f"https://www.youtube.com/watch?v={VIDEO_ID}&v=aaaaaaaaaaa",
            f"https://www.youtube.com:8443/watch?v={VIDEO_ID}",
            f"https://www.youtube.com:99999/watch?v={VIDEO_ID}",
            "https://user:pass@www.youtube.com/watch?v=aaaaaaaaaaa",
        ]
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(InvalidYoutubeUrl):
                    normalize_youtube_url(value)


class ImportAuthTest(unittest.TestCase):
    def test_api_key_is_mandatory_and_hidden_from_config_repr(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "PARSEHUB_IMPORT_API_KEY"):
                ImportApiConfig.from_env()
        with patch.dict(os.environ, {"PARSEHUB_IMPORT_API_KEY": ""}, clear=True):
            with self.assertRaisesRegex(ValueError, "PARSEHUB_IMPORT_API_KEY"):
                ImportApiConfig.from_env()
        with patch.dict(os.environ, {"PARSEHUB_IMPORT_API_KEY": "has whitespace"}, clear=True):
            with self.assertRaisesRegex(ValueError, "PARSEHUB_IMPORT_API_KEY"):
                ImportApiConfig.from_env()
        self.assertNotIn(API_KEY, repr(config_for(Path("/tmp/parsehub-config"))))

    def test_all_non_health_routes_require_bearer_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, running_server(config_for(Path(tmp)), FakeImporter()) as (
            base_url,
            _,
        ):
            status, _, body = request(f"{base_url}/healthz", authenticate=False)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"status": "ok"})

            job_id = "123e4567-e89b-12d3-a456-426614174000"
            protected = [
                ("POST", "/v1/imports"),
                ("GET", f"/v1/imports/{job_id}"),
                ("HEAD", f"/v1/imports/{job_id}"),
                ("GET", f"/v1/imports/{job_id}/video"),
                ("HEAD", f"/v1/imports/{job_id}/cover"),
            ]
            challenges: set[str] = set()
            for method, path in protected:
                with self.subTest(method=method, path=path, auth="missing"):
                    status, headers, _ = request(
                        f"{base_url}{path}",
                        method=method,
                        payload={"url": CANONICAL_URL} if method == "POST" else None,
                        authenticate=False,
                    )
                    self.assertEqual(status, 401)
                    self.assertEqual(headers["Connection"], "close")
                    challenges.add(headers["WWW-Authenticate"])
                with self.subTest(method=method, path=path, auth="wrong"):
                    status, headers, _ = request(
                        f"{base_url}{path}",
                        method=method,
                        payload={"url": CANONICAL_URL} if method == "POST" else None,
                        headers={"Authorization": "Bearer wrong-key"},
                        authenticate=False,
                    )
                    self.assertEqual(status, 401)
                    self.assertEqual(headers["Connection"], "close")
                    challenges.add(headers["WWW-Authenticate"])
            self.assertEqual(challenges, {'Bearer realm="parsehub-import-api"'})

    def test_duplicate_authorization_is_rejected_and_closes_connection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, running_server(config_for(Path(tmp)), FakeImporter()) as (
            base_url,
            _,
        ):
            parsed = urllib.parse.urlsplit(base_url)
            connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
            try:
                connection.putrequest(
                    "GET",
                    "/v1/imports/123e4567-e89b-12d3-a456-426614174000",
                )
                connection.putheader("Authorization", f"Bearer {API_KEY}")
                connection.putheader("Authorization", f"Bearer {API_KEY}")
                connection.endheaders()
                response = connection.getresponse()
                body = response.read()
                self.assertEqual(response.status, 401)
                self.assertEqual(response.getheader("Connection"), "close")
                self.assertEqual(response.getheader("WWW-Authenticate"), 'Bearer realm="parsehub-import-api"')
                self.assertNotIn(API_KEY, body.decode("utf-8"))
            finally:
                connection.close()

    def test_head_returns_metadata_without_a_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, running_server(config_for(Path(tmp)), FakeImporter()) as (
            base_url,
            _,
        ):
            status, _, body = request(
                f"{base_url}/v1/imports",
                method="POST",
                payload={"url": CANONICAL_URL},
            )
            self.assertEqual(status, 202)
            job_id = json.loads(body)["id"]
            status, headers, body = request(f"{base_url}/v1/imports/{job_id}", method="HEAD")
            self.assertEqual(status, 200)
            self.assertGreater(int(headers["Content-Length"]), 0)
            self.assertEqual(body, b"")


class ImportApiTest(unittest.TestCase):
    def test_api_success_returns_measured_assets_and_supports_range(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, running_server(config_for(Path(tmp)), FakeImporter()) as (
            base_url,
            _,
        ):
            status, headers, body = request(f"{base_url}/v1/imports", method="POST", payload={"url": CANONICAL_URL})
            self.assertEqual(status, 202)
            created = json.loads(body)
            self.assertEqual(created["status"], "queued")
            self.assertIn("Location", headers)

            completed = wait_for_status(base_url, created["id"], JobStatus.SUCCEEDED)
            self.assertEqual(completed["video"]["width"], 1920)
            self.assertEqual(completed["video"]["height"], 1080)
            self.assertEqual(completed["video"]["durationSeconds"], 125.25)
            self.assertEqual(completed["cover"]["width"], 32)
            self.assertEqual(completed["cover"]["height"], 18)

            status, _, video_body = request(completed["video"]["url"])
            self.assertEqual(status, 200)
            self.assertEqual(video_body, b"fake-video-bytes")

            status, range_headers, range_body = request(
                completed["video"]["url"],
                headers={"Range": "bytes=5-9"},
            )
            self.assertEqual(status, 206)
            self.assertEqual(range_headers["Content-Range"], "bytes 5-9/16")
            self.assertEqual(range_body, b"video")

    def test_invalid_requests_are_strict_and_do_not_accept_client_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, running_server(config_for(Path(tmp)), FakeImporter()) as (
            base_url,
            _,
        ):
            cases = [
                {"url": "https://example.com/video"},
                {"url": CANONICAL_URL, "cookies": "secret"},
                {"url": CANONICAL_URL, "format": "best"},
            ]
            for payload in cases:
                with self.subTest(payload=payload):
                    status, _, body = request(f"{base_url}/v1/imports", method="POST", payload=payload)
                    self.assertEqual(status, 400)
                    self.assertIn("error", json.loads(body))

            status, _, _ = request(
                f"{base_url}/v1/imports",
                method="POST",
                payload={"url": CANONICAL_URL},
                headers={"Content-Type": "text/plain"},
            )
            self.assertEqual(status, 415)

    def test_login_required_is_reported_as_a_distinct_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, running_server(
            config_for(Path(tmp)),
            LoginRequiredImporter(),
        ) as (base_url, _):
            status, _, body = request(
                f"{base_url}/v1/imports",
                method="POST",
                payload={"url": CANONICAL_URL},
            )
            self.assertEqual(status, 202)
            failed = wait_for_status(base_url, json.loads(body)["id"], JobStatus.FAILED)
            self.assertEqual(failed["error"]["code"], "login_required")
            self.assertNotIn("Netscape", json.dumps(failed["error"]))

    def test_queue_is_bounded(self) -> None:
        importer = BlockingImporter()
        with tempfile.TemporaryDirectory() as tmp:
            service = ImportService(
                config_for(Path(tmp), max_concurrency=1, queue_capacity=1),
                importer=importer,
            )
            try:
                first = service.submit(CANONICAL_URL)
                self.assertTrue(importer.started.wait(timeout=2))
                with self.assertRaises(QueueFullError):
                    service.submit(CANONICAL_URL)
                importer.release.set()
                self.assertTrue(service.wait_for_idle(timeout=5))
                self.assertEqual(service.get(first.id).status, JobStatus.SUCCEEDED)
            finally:
                importer.release.set()
                service.close(wait=True)

    def test_storage_capacity_is_reserved_per_job(self) -> None:
        importer = BlockingImporter()
        with tempfile.TemporaryDirectory() as tmp:
            service = ImportService(
                config_for(
                    Path(tmp),
                    max_file_bytes=1024 * 1024,
                    max_storage_bytes=3 * 1024 * 1024,
                ),
                importer=importer,
            )
            try:
                first = service.submit(CANONICAL_URL)
                self.assertTrue(importer.started.wait(timeout=2))
                with self.assertRaises(StorageFullError):
                    service.submit(CANONICAL_URL)
                importer.release.set()
                self.assertTrue(service.wait_for_idle(timeout=5))
                self.assertEqual(service.get(first.id).status, JobStatus.SUCCEEDED)
            finally:
                importer.release.set()
                service.close(wait=True)

    def test_storage_limit_is_reported_as_507(self) -> None:
        importer = BlockingImporter()
        with tempfile.TemporaryDirectory() as tmp:
            config = config_for(
                Path(tmp),
                max_file_bytes=1024 * 1024,
                max_storage_bytes=3 * 1024 * 1024,
            )
            try:
                with running_server(config, importer) as (base_url, _):
                    status, _, _ = request(
                        f"{base_url}/v1/imports",
                        method="POST",
                        payload={"url": CANONICAL_URL},
                    )
                    self.assertEqual(status, 202)
                    self.assertTrue(importer.started.wait(timeout=2))
                    status, _, body = request(
                        f"{base_url}/v1/imports",
                        method="POST",
                        payload={"url": CANONICAL_URL},
                    )
                    self.assertEqual(status, 507)
                    self.assertEqual(json.loads(body)["error"]["code"], "storage_full")
                    importer.release.set()
            finally:
                importer.release.set()

    def test_restart_marks_interrupted_jobs_failed_and_preserves_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = config_for(root)
            storage = ImportStorage(
                root,
                max_jobs=20,
                retention_seconds=3600,
                max_file_bytes=1024,
                max_storage_bytes=100 * 1024 * 1024,
            )
            interrupted = storage.create_queued(
                "123e4567-e89b-12d3-a456-426614174000",
                CANONICAL_URL,
                VIDEO_ID,
            )
            service = ImportService(config, importer=FakeImporter())
            try:
                recovered = service.get(interrupted.id)
                self.assertEqual(recovered.status, JobStatus.FAILED)
                self.assertEqual(recovered.error.code, "import_interrupted")
                success = service.submit(CANONICAL_URL)
                self.assertTrue(service.wait_for_idle(timeout=5))
                self.assertEqual(service.get(success.id).status, JobStatus.SUCCEEDED)
            finally:
                service.close(wait=True)

            restarted = ImportService(config, importer=FakeImporter())
            try:
                self.assertEqual(restarted.get(success.id).status, JobStatus.SUCCEEDED)
            finally:
                restarted.close(wait=True)


class PrivateCookieTest(unittest.TestCase):
    def test_cookie_file_is_copied_private_used_and_removed(self) -> None:
        original = (
            b"# Netscape HTTP Cookie File\n"
            b".youtube.com\tTRUE\t/\tTRUE\t0\tSID\ttest\n"
            b".example.com\tTRUE\t/\tTRUE\t0\tOTHER\tmust-not-be-used\n"
        )
        filtered = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\ttest\n"

        cookie_paths: list[Path] = []
        commands: list[list[str]] = []
        test = self

        def assert_private_cookie(path: Path) -> None:
            if path == cookie_source:
                raise AssertionError("cookie private copy reused source path")
            if path.read_bytes() != filtered:
                raise AssertionError("cookie private copy contains non-YouTube cookies")
            if stat.S_IMODE(path.stat().st_mode) != 0o600:
                raise AssertionError("cookie private copy is not mode 0600")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cookie_source = root / "cookies.txt"
            cookie_source.write_bytes(original)
            config = config_for(root / "data", youtube_cookies_file=cookie_source)
            work_dir = root / "work"
            work_dir.mkdir()

            async def fake_json(
                url: str,
                args: list[str],
                *,
                cookie_file: Path | None,
                timeout_seconds: float,
            ) -> dict[str, Any]:
                test.assertEqual(url, CANONICAL_URL)
                test.assertGreater(timeout_seconds, 0)
                commands.append(args)
                test.assertIsNotNone(cookie_file)
                cookie_path = cookie_file
                assert cookie_path is not None
                cookie_paths.append(cookie_path)
                assert_private_cookie(cookie_path)
                return {
                    "_type": "video",
                    "id": VIDEO_ID,
                    "availability": "public",
                    "width": 1920,
                    "height": 1080,
                    "formats": [
                        {
                            "ext": "mp4",
                            "vcodec": "avc1",
                            "acodec": "mp4a",
                            "width": 1920,
                            "height": 1080,
                        },
                    ],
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
                test.assertEqual(info_json["id"], VIDEO_ID)
                test.assertEqual(connections, 4)
                test.assertGreater(timeout_seconds, 0)
                commands.append(args)
                cookie_path = Path(args[args.index("--cookies") + 1])
                cookie_paths.append(cookie_path)
                assert_private_cookie(cookie_path)
                work_path = Path(outtmpl.replace("%(ext)s", "mp4"))
                work_path.write_bytes(b"video")
                Image.new("RGB", (16, 9)).save(work_path.with_suffix(".jpg"), format="JPEG")

            importer = YoutubeImporter(config)
            with (
                patch.object(importer, "_probe_video", new=AsyncMock(return_value=(1280, 720, 60.5))),
                patch("parsehub.import_api.downloader.run_ytdlp_json", side_effect=fake_json),
                patch("parsehub.import_api.downloader.run_ytdlp_download", side_effect=fake_download),
            ):
                result = asyncio.run(importer.import_video(normalize_youtube_url(CANONICAL_URL), work_dir))

            self.assertEqual(result.width, 1280)
            self.assertEqual(len(cookie_paths), 2)
            self.assertTrue(all(not path.exists() for path in cookie_paths))
            self.assertEqual(cookie_source.read_bytes(), original)
            self.assertTrue(all("--ignore-config" in command for command in commands))
            self.assertTrue(all("--js-runtimes" in command for command in commands))
            self.assertTrue(all("--no-remote-components" in command for command in commands))
            download_command = commands[1]
            self.assertIn("--cookies", download_command)
            format_selector = download_command[download_command.index("--format") + 1]
            self.assertEqual(format_selector, "bv*[height<=1080]+ba/b[height<=1080]")
            sort_value = download_command[download_command.index("--format-sort") + 1]
            self.assertTrue(sort_value.startswith("res,"))
            self.assertLess(sort_value.index("res"), sort_value.index("codec:h264"))


class CookieFileReplacementRaceTest(unittest.IsolatedAsyncioTestCase):
    COOKIE_TEXT = (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tprivate-session\n"
    )

    async def test_transient_enoent_retries_then_creates_private_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "youtube-cookies.txt"
            work_dir = root / "work"
            work_dir.mkdir()
            importer = YoutubeImporter(config_for(root / "data", youtube_cookies_file=source))
            sleep = AsyncMock()

            with (
                patch.object(
                    Path,
                    "read_text",
                    side_effect=[FileNotFoundError("replacement window"), self.COOKIE_TEXT],
                ) as read_text,
                patch("parsehub.import_api.downloader.asyncio.sleep", new=sleep),
            ):
                copied = await importer._copy_cookies(
                    work_dir,
                    deadline=time.monotonic() + 5,
                )

            self.assertIsNotNone(copied)
            assert copied is not None
            self.assertEqual(read_text.call_count, 2)
            sleep.assert_awaited_once_with(0.15)
            self.assertEqual(copied.read_text(encoding="utf-8"), self.COOKIE_TEXT)
            self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o600)

    async def test_permanent_enoent_retries_are_bounded_and_leak_no_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "secret" / "youtube-cookies.txt"
            work_dir = root / "work"
            work_dir.mkdir()
            importer = YoutubeImporter(config_for(root / "data", youtube_cookies_file=source))
            sleep = AsyncMock()

            with (
                patch.object(Path, "read_text", side_effect=FileNotFoundError(str(source))) as read_text,
                patch("parsehub.import_api.downloader.asyncio.sleep", new=sleep),
                self.assertRaises(ImportFailure) as raised,
            ):
                await importer._copy_cookies(work_dir, deadline=time.monotonic() + 5)

            self.assertEqual(raised.exception.code, "cookie_file_invalid")
            self.assertEqual(read_text.call_count, 4)
            self.assertEqual(
                sleep.await_args_list,
                [call(0.15), call(0.35), call(0.75)],
            )
            self.assertNotIn(str(source), raised.exception.public_message)
            self.assertFalse((work_dir / ".youtube-cookies.txt").exists())

    async def test_permission_failure_is_immediate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "youtube-cookies.txt"
            work_dir = root / "work"
            work_dir.mkdir()
            importer = YoutubeImporter(config_for(root / "data", youtube_cookies_file=source))
            sleep = AsyncMock()

            with (
                patch.object(
                    Path,
                    "read_text",
                    side_effect=PermissionError(str(source)),
                ) as read_text,
                patch("parsehub.import_api.downloader.asyncio.sleep", new=sleep),
                self.assertRaises(ImportFailure) as raised,
            ):
                await importer._copy_cookies(work_dir, deadline=time.monotonic() + 5)

            self.assertEqual(raised.exception.code, "cookie_file_invalid")
            read_text.assert_called_once()
            sleep.assert_not_awaited()
            self.assertNotIn(str(source), raised.exception.public_message)

    async def test_retry_wait_can_be_cancelled_without_creating_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "youtube-cookies.txt"
            work_dir = root / "work"
            work_dir.mkdir()
            importer = YoutubeImporter(config_for(root / "data", youtube_cookies_file=source))
            retry_wait_started = asyncio.Event()

            async def pending_retry_wait(_delay: float) -> None:
                retry_wait_started.set()
                await asyncio.Future()

            with (
                patch.object(Path, "read_text", side_effect=FileNotFoundError(str(source))),
                patch(
                    "parsehub.import_api.downloader.asyncio.sleep",
                    side_effect=pending_retry_wait,
                ),
            ):
                task = asyncio.create_task(
                    importer._copy_cookies(work_dir, deadline=time.monotonic() + 5)
                )
                await retry_wait_started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

            self.assertFalse((work_dir / ".youtube-cookies.txt").exists())


class ImportFailureTest(unittest.TestCase):
    def test_login_and_live_are_distinguished(self) -> None:
        source = normalize_youtube_url(CANONICAL_URL)
        with self.assertRaises(LoginRequiredFailure):
            YoutubeImporter._validate_metadata(source, {"id": VIDEO_ID, "availability": "private"})
        with self.assertRaisesRegex(ImportFailure, "普通视频"):
            YoutubeImporter._validate_metadata(source, {"id": VIDEO_ID, "live_status": "is_live"})
        self.assertIsInstance(
            YoutubeImporter._classify_failure("Sign in to confirm you're not a bot", fallback_code="metadata_failed"),
            LoginRequiredFailure,
        )

    def test_storyboard_only_metadata_is_rejected_before_download(self) -> None:
        source = normalize_youtube_url(CANONICAL_URL)
        metadata = {
            "id": VIDEO_ID,
            "availability": "public",
            "formats": [
                {"ext": "mhtml", "format_note": "storyboard", "vcodec": "none", "acodec": "none"},
            ],
        }
        with self.assertRaisesRegex(ImportFailure, "有声视频"):
            YoutubeImporter._validate_metadata(source, metadata)

    def test_format_selector_prioritizes_resolution_before_codec(self) -> None:
        landscape = YoutubeImporter._format_selector({"width": 1920, "height": 1080})
        portrait = YoutubeImporter._format_selector({"width": 720, "height": 1280})
        self.assertEqual(landscape, "bv*[height<=1080]+ba/b[height<=1080]")
        self.assertEqual(portrait, "bv*[width<=1080]+ba/b[width<=1080]")
        self.assertNotIn("vcodec", landscape)

        formats = [
            {
                "format_id": "360-avc",
                "url": "https://example.invalid/360-avc",
                "ext": "mp4",
                "vcodec": "avc1",
                "acodec": "none",
                "width": 640,
                "height": 360,
            },
            {
                "format_id": "1080-vp9",
                "url": "https://example.invalid/1080-vp9",
                "ext": "webm",
                "vcodec": "vp9",
                "acodec": "none",
                "width": 1920,
                "height": 1080,
            },
            {
                "format_id": "audio",
                "url": "https://example.invalid/audio",
                "ext": "webm",
                "vcodec": "none",
                "acodec": "opus",
            },
        ]
        with YoutubeDL(
            {
                "quiet": True,
                "format": landscape,
                "format_sort": ["res", "fps", "codec:h264", "acodec:m4a"],
            }
        ) as youtube_dl:
            selected = youtube_dl.process_video_result(
                {"id": VIDEO_ID, "title": "test", "_type": "video", "formats": formats},
                download=False,
            )
        self.assertEqual(selected["requested_formats"][0]["format_id"], "1080-vp9")

    def test_ffprobe_timeout_and_cancellation_terminate_child(self) -> None:
        class RunningProbe:
            returncode: int | None = None

            async def communicate(self) -> tuple[bytes, bytes]:
                await asyncio.Future()
                return b"", b""

        importer = YoutubeImporter(config_for(Path("/tmp/parsehub-unused")))

        async def timeout_case() -> None:
            terminate = AsyncMock()
            with (
                patch(
                    "parsehub.import_api.downloader.asyncio.create_subprocess_exec",
                    new=AsyncMock(return_value=RunningProbe()),
                ),
                patch("parsehub.import_api.downloader.terminate_process", new=terminate),
                self.assertRaisesRegex(ImportFailure, "时间上限"),
            ):
                await importer._probe_video(Path("unused.mp4"), deadline=time.monotonic() + 0.01)
            terminate.assert_awaited_once()

        async def cancellation_case() -> None:
            terminate = AsyncMock()
            with (
                patch(
                    "parsehub.import_api.downloader.asyncio.create_subprocess_exec",
                    new=AsyncMock(return_value=RunningProbe()),
                ),
                patch("parsehub.import_api.downloader.terminate_process", new=terminate),
            ):
                task = asyncio.create_task(
                    importer._probe_video(Path("unused.mp4"), deadline=time.monotonic() + 5)
                )
                await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            terminate.assert_awaited_once()

        asyncio.run(timeout_case())
        asyncio.run(cancellation_case())


if __name__ == "__main__":
    unittest.main()
