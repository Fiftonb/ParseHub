from __future__ import annotations

import os
import re
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

COOKIE_FILENAME = "youtube-cookies.txt"
MAX_COOKIE_BYTES = 1024 * 1024
MAX_COOKIE_LINES = 10_000

_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_AUTH_COOKIE_NAMES = frozenset(
    {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "__Secure-1PSID",
        "__Secure-1PAPISID",
        "__Secure-3PSID",
        "__Secure-3PAPISID",
    }
)


class CookieValidationError(ValueError):
    pass


class CookieInstallError(RuntimeError):
    def __init__(self, *, replaced: bool) -> None:
        super().__init__("cookie file install failed")
        self.replaced = replaced


@dataclass(frozen=True)
class CookieRecord:
    http_only: bool
    leading_dot: bool
    domain: str
    include_subdomains: bool
    path: str
    secure: bool
    expires: int
    name: str
    value: str
    youtube: bool

    def serialize(self) -> str:
        domain = f"{'.' if self.leading_dot else ''}{self.domain}"
        if self.http_only:
            domain = f"#HttpOnly_{domain}"
        return "\t".join(
            (
                domain,
                "TRUE" if self.include_subdomains else "FALSE",
                self.path,
                "TRUE" if self.secure else "FALSE",
                str(self.expires),
                self.name,
                self.value,
            )
        )


def _truth_field(value: str, label: str) -> bool:
    normalized = value.upper()
    if normalized == "TRUE":
        return True
    if normalized == "FALSE":
        return False
    raise CookieValidationError(f"invalid Netscape {label} field")


def _parse_cookie_line(line: str, line_number: int) -> CookieRecord | None:
    if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
        return None
    fields = line.split("\t")
    if len(fields) != 7:
        raise CookieValidationError(f"invalid Netscape cookie record at line {line_number}")

    raw_domain, include_subdomains, cookie_path, secure, expires, name, value = fields
    http_only = raw_domain.startswith("#HttpOnly_")
    domain_value = raw_domain.removeprefix("#HttpOnly_")
    leading_dot = domain_value.startswith(".")
    domain = domain_value.removeprefix(".").lower()
    if (
        not domain
        or domain.startswith(".")
        or ".." in domain
        or not _DOMAIN_RE.fullmatch(domain)
        or ":" in domain
        or "/" in domain
    ):
        raise CookieValidationError(f"invalid cookie domain at line {line_number}")
    if not cookie_path.startswith("/") or any(character in cookie_path for character in "\r\n"):
        raise CookieValidationError(f"invalid cookie path at line {line_number}")
    if not _COOKIE_NAME_RE.fullmatch(name):
        raise CookieValidationError(f"invalid cookie name at line {line_number}")
    if not value or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise CookieValidationError(f"empty or invalid cookie value at line {line_number}")
    if not expires.isdigit():
        raise CookieValidationError(f"invalid cookie expiry at line {line_number}")

    return CookieRecord(
        http_only=http_only,
        leading_dot=leading_dot,
        domain=domain,
        include_subdomains=_truth_field(include_subdomains, "domain"),
        path=cookie_path,
        secure=_truth_field(secure, "secure"),
        expires=int(expires),
        name=name,
        value=value,
        youtube=domain == "youtube.com" or domain.endswith(".youtube.com"),
    )


def normalize_cookie_payload(raw: bytes, *, now: int | None = None) -> bytes:
    if not raw or len(raw) > MAX_COOKIE_BYTES:
        raise CookieValidationError("cookie file has an invalid size")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CookieValidationError("cookie file is not valid UTF-8 Netscape text") from exc

    lines = text.splitlines()
    if len(lines) > MAX_COOKIE_LINES:
        raise CookieValidationError("cookie file contains too many lines")

    current_time = int(time.time()) if now is None else now
    accepted: list[CookieRecord] = []
    auth_names: set[str] = set()
    has_login_info = False
    for line_number, line in enumerate(lines, start=1):
        record = _parse_cookie_line(line, line_number)
        if record is None or not record.youtube:
            continue
        if record.expires and record.expires < current_time:
            continue
        accepted.append(record)
        if record.name == "LOGIN_INFO":
            has_login_info = True
        if record.name in _AUTH_COOKIE_NAMES:
            auth_names.add(record.name)

    if not accepted:
        raise CookieValidationError("no current youtube.com cookies found")
    if not has_login_info and len(auth_names) < 2:
        raise CookieValidationError("no non-anonymous YouTube login session found")

    output = "# Netscape HTTP Cookie File\n" + "\n".join(record.serialize() for record in accepted) + "\n"
    payload = output.encode("utf-8")
    if len(payload) > MAX_COOKIE_BYTES:
        raise CookieValidationError("filtered cookie file exceeds the size limit")
    return payload


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def install_cookie_payload(
    payload: bytes,
    directory: Path,
    group_gid: int | None = None,
    *,
    sync_directory: Callable[[Path], None] | None = None,
) -> None:
    if not payload or len(payload) > MAX_COOKIE_BYTES:
        raise CookieValidationError("cookie file has an invalid size")

    directory = directory.expanduser()
    replaced = False
    descriptor: int | None = None
    temporary_path: Path | None = None
    try:
        if directory.is_symlink():
            raise OSError("destination directory must not be a symlink")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory_stat = directory.lstat()
        if not stat.S_ISDIR(directory_stat.st_mode) or stat.S_ISLNK(directory_stat.st_mode):
            raise OSError("destination path must be a directory")
        if directory_stat.st_uid != os.geteuid():
            raise OSError("destination directory must be owned by the current user")
        if group_gid is not None:
            os.chown(directory, -1, group_gid)
            os.chmod(directory, 0o750)
        else:
            os.chmod(directory, 0o700)

        descriptor, temporary_name = tempfile.mkstemp(prefix=".youtube-cookies.", dir=directory)
        temporary_path = Path(temporary_name)
        if group_gid is not None:
            os.fchown(descriptor, -1, group_gid)
            os.fchmod(descriptor, 0o640)
        else:
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, directory / COOKIE_FILENAME)
        temporary_path = None
        replaced = True
        (sync_directory or _fsync_directory)(directory)
    except (OSError, CookieValidationError) as exc:
        if isinstance(exc, CookieValidationError):
            raise
        raise CookieInstallError(replaced=replaced) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


__all__ = [
    "COOKIE_FILENAME",
    "MAX_COOKIE_BYTES",
    "MAX_COOKIE_LINES",
    "CookieInstallError",
    "CookieValidationError",
    "install_cookie_payload",
    "normalize_cookie_payload",
]
