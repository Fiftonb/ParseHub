from __future__ import annotations

import hmac
import json
import logging
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..youtube_session import (
    MAX_COOKIE_BYTES,
    CookieInstallError,
    CookieValidationError,
    install_cookie_payload,
    normalize_cookie_payload,
)
from .config import ImportApiConfig
from .models import JobStatus
from .service import ImportService, QueueFullError, StorageFullError
from .storage import JobExpired, JobNotFound
from .urls import InvalidYoutubeUrl

_MAX_REQUEST_BYTES = 8192
_IMPORT_PATH = re.compile(r"^/v1/imports/([0-9a-f-]{36})(?:/(video|cover))?$")
_SESSION_PATH = "/v1/youtube-session"
_AUTH_CHALLENGE = 'Bearer realm="parsehub-import-api"'
_MANAGEMENT_AUTH_CHALLENGE = 'Bearer realm="parsehub-youtube-session-management"'
_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


class ImportHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], service: ImportService) -> None:
        super().__init__(address, ImportRequestHandler)
        self.service = service


class ImportRequestHandler(BaseHTTPRequestHandler):
    server: ImportHttpServer
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self._handle_read(head=False)

    def do_HEAD(self) -> None:
        self._handle_read(head=True)

    def do_POST(self) -> None:
        if not self._authorize(head=False):
            return
        path = urlparse(self.path).path
        if path != "/v1/imports":
            self._error(HTTPStatus.NOT_FOUND, "not_found", "接口不存在。")
            return
        content_type = self.headers.get_content_type()
        if content_type != "application/json":
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_media_type", "请求必须使用 application/json。")
            return
        body = self._read_json_body()
        if body is None:
            return
        if set(body) != {"url"} or not isinstance(body.get("url"), str):
            self._error(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "请求只能包含一个字符串字段 url。",
            )
            return
        try:
            job = self.server.service.submit(body["url"])
        except InvalidYoutubeUrl as exc:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_youtube_url", str(exc))
            return
        except QueueFullError:
            self._error(HTTPStatus.TOO_MANY_REQUESTS, "queue_full", "导入队列已满，请稍后重试。")
            return
        except StorageFullError:
            self._error(
                HTTPStatus.INSUFFICIENT_STORAGE,
                "storage_full",
                "导入存储空间预留额度已满，请等待已有任务过期。",
            )
            return

        data = job.to_public(self.server.service.config.public_base_url)
        self._json(
            HTTPStatus.ACCEPTED,
            data,
            extra_headers={"Location": f"/v1/imports/{job.id}"},
        )

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        if path != _SESSION_PATH or self.server.service.config.youtube_session_management_token is None:
            self._reject_unread_request(HTTPStatus.NOT_FOUND, "not_found", "接口不存在。")
            return
        if not self._authorize_management():
            return
        content_type = self.headers.get_content_type()
        if content_type not in {"application/x-netscape-cookie-file", "text/plain"}:
            self._reject_unread_request(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "unsupported_media_type",
                "请求必须使用 Netscape Cookie 文件格式。",
            )
            return
        raw = self._read_raw_body(MAX_COOKIE_BYTES)
        if raw is None:
            return
        try:
            payload = normalize_cookie_payload(raw)
        except CookieValidationError:
            self._error(
                HTTPStatus.BAD_REQUEST,
                "invalid_youtube_session",
                "YouTube session 文件无效、已过期或不是完整的登录导出。",
            )
            return
        write_dir = self.server.service.config.youtube_session_write_dir
        if write_dir is None:
            self._error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "session_management_unavailable",
                "YouTube session 管理未启用。",
            )
            return
        try:
            install_cookie_payload(payload, write_dir)
        except CookieInstallError as exc:
            if exc.replaced:
                logging.getLogger("parsehub.import_api").warning(
                    "YouTube session replacement completed without confirmed directory durability"
                )
                self._error(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "session_update_unconfirmed",
                    "YouTube session 已替换，但目录持久化未确认；可安全重试同一文件。",
                )
            else:
                logging.getLogger("parsehub.import_api").warning("YouTube session replacement failed before commit")
                self._error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "session_update_failed",
                    "YouTube session 更新失败，原文件保持不变。",
                )
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_read(self, *, head: bool) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._json(HTTPStatus.OK, {"status": "ok"}, head=head)
            return
        if path == _SESSION_PATH:
            self._error(
                HTTPStatus.METHOD_NOT_ALLOWED,
                "method_not_allowed",
                "YouTube session 不接受读取。",
                head=head,
                extra_headers={"Allow": "PUT"},
            )
            return
        if not self._authorize(head=head):
            return

        match = _IMPORT_PATH.fullmatch(path)
        if match is None:
            self._error(HTTPStatus.NOT_FOUND, "not_found", "接口不存在。", head=head)
            return
        job_id, asset_kind = match.groups()
        if asset_kind is None:
            try:
                data = self.server.service.public(job_id)
            except JobExpired:
                self._error(HTTPStatus.GONE, "import_expired", "导入记录已过期。", head=head)
                return
            except JobNotFound:
                self._error(HTTPStatus.NOT_FOUND, "import_not_found", "导入记录不存在。", head=head)
                return
            self._json(HTTPStatus.OK, data, head=head)
            return

        try:
            job = self.server.service.get(job_id)
        except JobExpired:
            self._error(HTTPStatus.GONE, "import_expired", "导入记录已过期。", head=head)
            return
        except JobNotFound:
            self._error(HTTPStatus.NOT_FOUND, "import_not_found", "导入记录不存在。", head=head)
            return
        if job.status != JobStatus.SUCCEEDED:
            self._error(HTTPStatus.CONFLICT, "import_not_ready", "导入尚未成功完成。", head=head)
            return
        try:
            asset_path = self.server.service.asset_path(job_id, asset_kind)
        except JobNotFound:
            self._error(HTTPStatus.NOT_FOUND, "asset_not_found", "导入文件不存在。", head=head)
            return
        self._serve_file(asset_path, head=head)

    def _authorize(self, *, head: bool) -> bool:
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1:
            return self._unauthorized(head=head)
        scheme, separator, credential = values[0].partition(" ")
        if (
            separator
            and scheme.lower() == "bearer"
            and credential
            and hmac.compare_digest(
                credential.encode("utf-8"),
                self.server.service.config.api_key.encode("utf-8"),
            )
        ):
            return True
        return self._unauthorized(head=head)

    def _authorize_management(self) -> bool:
        management_token = self.server.service.config.youtube_session_management_token
        values = self.headers.get_all("Authorization", [])
        if management_token is not None and len(values) == 1:
            scheme, separator, credential = values[0].partition(" ")
            if (
                separator
                and scheme.lower() == "bearer"
                and credential
                and hmac.compare_digest(
                    credential.encode("utf-8"),
                    management_token.encode("utf-8"),
                )
            ):
                return True
        self.close_connection = True
        self._error(
            HTTPStatus.UNAUTHORIZED,
            "unauthorized",
            "缺少或无效的 YouTube session 管理凭据。",
            extra_headers={
                "WWW-Authenticate": _MANAGEMENT_AUTH_CHALLENGE,
                "Connection": "close",
            },
        )
        return False

    def _unauthorized(self, *, head: bool) -> bool:
        self.close_connection = True
        self._error(
            HTTPStatus.UNAUTHORIZED,
            "unauthorized",
            "缺少或无效的 API 凭据。",
            head=head,
            extra_headers={
                "WWW-Authenticate": _AUTH_CHALLENGE,
                "Connection": "close",
            },
        )
        return False

    def _read_json_body(self) -> dict[str, Any] | None:
        content_length = self.headers.get("Content-Length")
        if content_length is None:
            self._error(HTTPStatus.LENGTH_REQUIRED, "length_required", "请求缺少 Content-Length。")
            return None
        try:
            length = int(content_length)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_request", "Content-Length 无效。")
            return None
        if length < 1 or length > _MAX_REQUEST_BYTES:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request_too_large", "请求体过大。")
            return None
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_json", "请求体必须是有效 JSON。")
            return None
        if not isinstance(payload, dict):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_request", "JSON 顶层必须是对象。")
            return None
        return payload

    def _read_raw_body(self, maximum_bytes: int) -> bytes | None:
        if self.headers.get("Transfer-Encoding") is not None:
            self._reject_unread_request(
                HTTPStatus.LENGTH_REQUIRED,
                "length_required",
                "请求必须提供 Content-Length。",
            )
            return None
        content_lengths = self.headers.get_all("Content-Length", [])
        if len(content_lengths) != 1:
            self._reject_unread_request(
                HTTPStatus.BAD_REQUEST,
                "invalid_length",
                "Content-Length 缺失或重复。",
            )
            return None
        content_length = content_lengths[0].strip()
        if not content_length.isascii() or not content_length.isdecimal():
            self._reject_unread_request(
                HTTPStatus.BAD_REQUEST,
                "invalid_length",
                "Content-Length 无效。",
            )
            return None
        length = int(content_length)
        if length < 1:
            self._reject_unread_request(HTTPStatus.BAD_REQUEST, "invalid_request", "请求体不能为空。")
            return None
        if length > maximum_bytes:
            self._reject_unread_request(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "request_too_large",
                "请求体过大。",
            )
            return None
        body = self.rfile.read(length)
        if len(body) != length:
            self.close_connection = True
            self._error(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "请求体不完整。",
                extra_headers={"Connection": "close"},
            )
            return None
        return body

    def _reject_unread_request(self, status: HTTPStatus, code: str, message: str) -> None:
        self.close_connection = True
        self._error(status, code, message, extra_headers={"Connection": "close"})

    def _serve_file(self, path: Path, *, head: bool) -> None:
        size = path.stat().st_size
        start = 0
        end = size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range")
        if range_header:
            parsed_range = self._parse_range(range_header, size)
            if parsed_range is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed_range
            status = HTTPStatus.PARTIAL_CONTENT

        content_length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=3600")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return

        with path.open("rb") as stream:
            stream.seek(start)
            remaining = content_length
            while remaining > 0:
                chunk = stream.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    @staticmethod
    def _parse_range(value: str, size: int) -> tuple[int, int] | None:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip())
        if match is None:
            return None
        start_text, end_text = match.groups()
        if not start_text and not end_text:
            return None
        if not start_text:
            suffix_length = int(end_text)
            if suffix_length <= 0:
                return None
            start = max(0, size - suffix_length)
            return start, size - 1
        start = int(start_text)
        end = size - 1 if not end_text else min(int(end_text), size - 1)
        if start >= size or start > end:
            return None
        return start, end

    def _json(
        self,
        status: HTTPStatus,
        payload: object,
        *,
        extra_headers: dict[str, str] | None = None,
        head: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _error(
        self,
        status: HTTPStatus,
        code: str,
        message: str,
        *,
        head: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._json(
            status,
            {"error": {"code": code, "message": message}},
            extra_headers=extra_headers,
            head=head,
        )

    def log_message(self, format: str, *args: object) -> None:
        message = format % args
        request_line = getattr(self, "requestline", "")
        if request_line:
            safe_request_line = (
                f"{getattr(self, 'command', '-')} "
                f"{urlparse(getattr(self, 'path', '')).path} "
                f"{getattr(self, 'request_version', '-')}"
            )
            message = message.replace(request_line, safe_request_line)
        logging.getLogger("parsehub.import_api").info("%s - %s", self.address_string(), message)


def create_http_server(config: ImportApiConfig) -> ImportHttpServer:
    return ImportHttpServer((config.bind, config.port), ImportService(config))


def run_server(config: ImportApiConfig) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = create_http_server(config)
    logging.getLogger("parsehub.import_api").info(
        "import API listening on http://%s:%s, storage=%s",
        config.bind,
        config.port,
        config.storage_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.service.close(wait=True)


__all__ = ["ImportHttpServer", "create_http_server", "run_server"]
