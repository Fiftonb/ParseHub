import http.client
import json
import os
import socket
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from parsehub.import_api.config import ImportApiConfig
from parsehub.import_api.server import ImportHttpServer
from parsehub.import_api.service import ImportService

API_KEY = "test-import-key"
MANAGEMENT_TOKEN = "test-session-management-token"

SESSION_V1 = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\told-sid\n"
    ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tHSID\told-hsid\n"
    ".example.com\tTRUE\t/\tTRUE\t4102444800\tSID\tforeign\n"
)
SESSION_V2 = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\tnew-sid\n"
    ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tHSID\tnew-hsid\n"
)


class NoopImporter:
    async def import_video(self, source: Any, work_dir: Path, progress: Any = None) -> Any:
        raise AssertionError("the session API tests never submit an import")


def config_for(root: Path, **overrides: Any) -> ImportApiConfig:
    values = {
        "api_key": API_KEY,
        "bind": "127.0.0.1",
        "port": 0,
        "public_base_url": "http://127.0.0.1:8765",
        "storage_dir": root / "imports",
        "max_concurrency": 1,
        "queue_capacity": 1,
        "job_timeout_seconds": 20,
        "max_file_bytes": 1024 * 1024,
        "max_storage_bytes": 4 * 1024 * 1024,
        "retention_seconds": 3600,
        "max_jobs": 10,
    }
    values.update(overrides)
    return ImportApiConfig(**values)


@contextmanager
def running_server(config: ImportApiConfig) -> Iterator[str]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((config.bind, 0))
        port = listener.getsockname()[1]
    config = replace(config, port=port, public_base_url=f"http://{config.bind}:{port}")
    service = ImportService(config, importer=NoopImporter())
    server = ImportHttpServer((config.bind, config.port), service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        service.close(wait=True)


def put_session(
    base_url: str,
    payload: bytes,
    *,
    token: str | None = MANAGEMENT_TOKEN,
) -> tuple[int, dict[str, str], bytes]:
    headers = {"Content-Type": "application/x-netscape-cookie-file"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"{base_url}/v1/youtube-session",
        data=payload,
        method="PUT",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def request_get(base_url: str, path: str, *, token: str | None = None) -> tuple[int, dict[str, str], bytes]:
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    request = urllib.request.Request(f"{base_url}{path}", method="GET", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def truncated_put(base_url: str, payload: bytes, sent_bytes: int) -> tuple[int, bytes]:
    parsed = urllib.parse.urlsplit(base_url)
    assert parsed.hostname is not None
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        connection.putrequest("PUT", "/v1/youtube-session")
        connection.putheader("Authorization", f"Bearer {MANAGEMENT_TOKEN}")
        connection.putheader("Content-Type", "application/x-netscape-cookie-file")
        connection.putheader("Content-Length", str(len(payload)))
        connection.endheaders(payload[:sent_bytes])
        assert connection.sock is not None
        connection.sock.shutdown(socket.SHUT_WR)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def put_with_headers(
    base_url: str,
    *,
    content_lengths: tuple[str, ...],
    content_type: str,
    payload: bytes,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urllib.parse.urlsplit(base_url)
    assert parsed.hostname is not None
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        connection.putrequest("PUT", "/v1/youtube-session")
        connection.putheader("Authorization", f"Bearer {MANAGEMENT_TOKEN}")
        connection.putheader("Content-Type", content_type)
        for content_length in content_lengths:
            connection.putheader("Content-Length", content_length)
        connection.endheaders(payload)
        response = connection.getresponse()
        headers = dict(response.getheaders())
        return response.status, headers, response.read()
    finally:
        connection.close()


class SessionManagementConfigTest(unittest.TestCase):
    def test_management_mode_requires_a_separate_token_and_existing_write_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_dir = root / "session"
            write_dir.mkdir()
            environment = {
                "PARSEHUB_IMPORT_API_KEY": API_KEY,
                "PARSEHUB_IMPORT_YOUTUBE_SESSION_MANAGEMENT_TOKEN": MANAGEMENT_TOKEN,
                "PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR": str(write_dir),
            }
            with patch.dict(os.environ, environment, clear=True):
                config = ImportApiConfig.from_env()

            self.assertEqual(config.youtube_session_write_dir, write_dir.resolve())
            self.assertEqual(config.youtube_cookies_file, write_dir.resolve() / "youtube-cookies.txt")
            self.assertNotIn(MANAGEMENT_TOKEN, repr(config))

            with patch.dict(os.environ, {"PARSEHUB_IMPORT_API_KEY": API_KEY}, clear=True):
                legacy = ImportApiConfig.from_env()
            self.assertIsNone(legacy.youtube_session_management_token)
            self.assertIsNone(legacy.youtube_session_write_dir)

    def test_management_mode_rejects_missing_directory_or_reused_import_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_dir = Path(tmp) / "session"
            write_dir.mkdir()
            with (
                patch.dict(
                    os.environ,
                    {
                        "PARSEHUB_IMPORT_API_KEY": API_KEY,
                        "PARSEHUB_IMPORT_YOUTUBE_SESSION_MANAGEMENT_TOKEN": MANAGEMENT_TOKEN,
                    },
                    clear=True,
                ),
                self.assertRaisesRegex(ValueError, "WRITE_DIR"),
            ):
                ImportApiConfig.from_env()
            with (
                patch.dict(
                    os.environ,
                    {
                        "PARSEHUB_IMPORT_API_KEY": API_KEY,
                        "PARSEHUB_IMPORT_YOUTUBE_SESSION_MANAGEMENT_TOKEN": API_KEY,
                        "PARSEHUB_IMPORT_YOUTUBE_SESSION_WRITE_DIR": str(write_dir),
                    },
                    clear=True,
                ),
                self.assertRaisesRegex(ValueError, "必须不同"),
            ):
                ImportApiConfig.from_env()


class SessionManagementApiTest(unittest.TestCase):
    def test_management_endpoint_is_opt_in_and_never_readable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = config_for(root)
            with running_server(config) as base_url:
                status, _, body = put_session(base_url, SESSION_V1.encode())
                self.assertEqual(status, 404)
                self.assertEqual(json.loads(body)["error"]["code"], "not_found")

            session_dir = root / "session"
            session_dir.mkdir()
            managed = config_for(
                root,
                youtube_session_management_token=MANAGEMENT_TOKEN,
                youtube_session_write_dir=session_dir,
                youtube_cookies_file=session_dir / "youtube-cookies.txt",
            )
            with running_server(managed) as base_url:
                status, headers, body = request_get(
                    base_url,
                    "/v1/youtube-session",
                    token=MANAGEMENT_TOKEN,
                )
                self.assertEqual(status, 405)
                self.assertEqual(headers["Allow"], "PUT")
                self.assertEqual(json.loads(body)["error"]["code"], "method_not_allowed")
                self.assertFalse((session_dir / "youtube-cookies.txt").exists())

    def test_import_key_cannot_replace_the_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            config = config_for(
                root,
                youtube_session_management_token=MANAGEMENT_TOKEN,
                youtube_session_write_dir=session_dir,
                youtube_cookies_file=session_dir / "youtube-cookies.txt",
            )
            with running_server(config) as base_url:
                status, headers, body = put_session(
                    base_url,
                    SESSION_V1.encode(),
                    token=API_KEY,
                )

            self.assertEqual(status, 401)
            self.assertEqual(
                headers["WWW-Authenticate"],
                'Bearer realm="parsehub-youtube-session-management"',
            )
            self.assertNotIn(API_KEY, body.decode())
            self.assertFalse((session_dir / "youtube-cookies.txt").exists())

    def test_management_upload_filters_to_youtube_and_has_no_response_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir(mode=0o755)
            target = session_dir / "youtube-cookies.txt"
            config = config_for(
                root,
                youtube_session_management_token=MANAGEMENT_TOKEN,
                youtube_session_write_dir=session_dir,
                youtube_cookies_file=target,
            )
            with running_server(config) as base_url:
                status, headers, body = put_session(base_url, SESSION_V1.encode())

            self.assertEqual(status, 204)
            self.assertEqual(body, b"")
            self.assertEqual(headers["Cache-Control"], "no-store")
            installed = target.read_text(encoding="utf-8")
            self.assertIn("old-sid", installed)
            self.assertNotIn("foreign", installed)
            self.assertNotIn("old-sid", body.decode())
            self.assertEqual(stat.S_IMODE(session_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_invalid_anonymous_and_truncated_updates_preserve_the_previous_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            target = session_dir / "youtube-cookies.txt"
            config = config_for(
                root,
                youtube_session_management_token=MANAGEMENT_TOKEN,
                youtube_session_write_dir=session_dir,
                youtube_cookies_file=target,
            )
            with running_server(config) as base_url:
                first, _, _ = put_session(base_url, SESSION_V1.encode())
                self.assertEqual(first, 204)
                previous = target.read_bytes()

                malformed, _, _ = put_session(
                    base_url,
                    b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\tbroken\n",
                )
                self.assertEqual(malformed, 400)
                self.assertEqual(target.read_bytes(), previous)

                anonymous, _, _ = put_session(
                    base_url,
                    b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t4102444800\tPREF\tvisitor\n",
                )
                self.assertEqual(anonymous, 400)
                self.assertEqual(target.read_bytes(), previous)

                truncated, truncated_body = truncated_put(base_url, SESSION_V2.encode(), 30)
                self.assertEqual(truncated, 400)
                self.assertNotIn(b"new-sid", truncated_body)
                self.assertEqual(target.read_bytes(), previous)

    def test_rejected_unread_put_closes_and_ambiguous_lengths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            config = config_for(
                root,
                youtube_session_management_token=MANAGEMENT_TOKEN,
                youtube_session_write_dir=session_dir,
                youtube_cookies_file=session_dir / "youtube-cookies.txt",
            )
            with running_server(config) as base_url:
                status, headers, _ = put_with_headers(
                    base_url,
                    content_lengths=(str(len(SESSION_V1)),),
                    content_type="application/json",
                    payload=SESSION_V1.encode(),
                )
                self.assertEqual(status, 415)
                self.assertEqual(headers["Connection"], "close")

                for lengths in ((str(len(SESSION_V1)), str(len(SESSION_V1))), ("50, 50",)):
                    with self.subTest(lengths=lengths):
                        status, headers, body = put_with_headers(
                            base_url,
                            content_lengths=lengths,
                            content_type="application/x-netscape-cookie-file",
                            payload=SESSION_V1.encode(),
                        )
                        self.assertEqual(status, 400)
                        self.assertEqual(headers["Connection"], "close")
                        self.assertEqual(json.loads(body)["error"]["code"], "invalid_length")
            self.assertFalse((session_dir / "youtube-cookies.txt").exists())

    def test_access_logs_do_not_include_query_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = config_for(Path(tmp))
            with (
                running_server(config) as base_url,
                self.assertLogs("parsehub.import_api", level="INFO") as captured,
            ):
                status, _, _ = request_get(base_url, "/healthz?token=query-secret")

            self.assertEqual(status, 200)
            self.assertNotIn("query-secret", "\n".join(captured.output))
            self.assertIn("/healthz", "\n".join(captured.output))

    def test_failure_before_replace_preserves_old_and_unconfirmed_sync_is_retryable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            target = session_dir / "youtube-cookies.txt"
            config = config_for(
                root,
                youtube_session_management_token=MANAGEMENT_TOKEN,
                youtube_session_write_dir=session_dir,
                youtube_cookies_file=target,
            )
            with running_server(config) as base_url:
                self.assertEqual(put_session(base_url, SESSION_V1.encode())[0], 204)
                previous = target.read_bytes()

                with patch("parsehub.youtube_session.os.replace", side_effect=OSError("injected")):
                    status, _, _ = put_session(base_url, SESSION_V2.encode())
                self.assertEqual(status, 500)
                self.assertEqual(target.read_bytes(), previous)

                with patch("parsehub.youtube_session._fsync_directory", side_effect=OSError("injected")):
                    status, _, _ = put_session(base_url, SESSION_V2.encode())
                self.assertEqual(status, 503)
                self.assertIn("new-sid", target.read_text(encoding="utf-8"))
                self.assertEqual(put_session(base_url, SESSION_V2.encode())[0], 204)


if __name__ == "__main__":
    unittest.main()
