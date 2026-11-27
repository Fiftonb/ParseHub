#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

COOKIE_FILENAME = "youtube-cookies.txt"
MAX_COOKIE_BYTES = 1024 * 1024
MAX_COOKIE_LINES = 10_000
SSH_TIMEOUT_SECONDS = 120
ENV_SOURCE = "PARSEHUB_YOUTUBE_SESSION_SOURCE"
ENV_LOCAL_DIR = "PARSEHUB_YOUTUBE_SESSION_DIR"
ENV_GROUP_GID = "PARSEHUB_YOUTUBE_SESSION_GID"
ENV_SSH_TARGET = "PARSEHUB_YOUTUBE_SSH_TARGET"
ENV_SSH_KNOWN_HOSTS = "PARSEHUB_YOUTUBE_SSH_KNOWN_HOSTS"
ENV_REMOTE_DIR = "PARSEHUB_YOUTUBE_REMOTE_DIR"

_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_SSH_TARGET_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]*$")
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

_REMOTE_INSTALLER = r"""
import hashlib
import os
import pathlib
import stat
import sys
import tempfile

expected_digest, expected_size, directory, filename, gid_text, dir_mode_text, file_mode_text = sys.argv[1:]
expected_size = int(expected_size)
if expected_size < 1 or expected_size > 1048576:
    raise SystemExit(10)
payload = sys.stdin.buffer.read(expected_size + 1)
if len(payload) != expected_size:
    raise SystemExit(10)
if hashlib.sha256(payload).hexdigest() != expected_digest:
    raise SystemExit(10)

directory_path = pathlib.Path(directory)
try:
    directory_stat = os.lstat(directory_path)
except OSError:
    raise SystemExit(11)
if not stat.S_ISDIR(directory_stat.st_mode) or stat.S_ISLNK(directory_stat.st_mode):
    raise SystemExit(11)
if os.geteuid() != directory_stat.st_uid:
    raise SystemExit(12)

gid = int(gid_text)
try:
    if gid:
        os.chown(directory_path, -1, gid)
    os.chmod(directory_path, int(dir_mode_text, 8))
except OSError:
    raise SystemExit(12)

target = directory_path / filename
temporary_path = None
replaced = False
try:
    descriptor, temporary_name = tempfile.mkstemp(prefix=".youtube-cookies.", dir=directory_path)
    temporary_path = pathlib.Path(temporary_name)
    if gid:
        os.fchown(descriptor, -1, gid)
    os.fchmod(descriptor, int(file_mode_text, 8))
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary_path, target)
    temporary_path = None
    replaced = True
    directory_descriptor = os.open(directory_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)
except OSError:
    raise SystemExit(14 if replaced else 13)
finally:
    if temporary_path is not None:
        temporary_path.unlink(missing_ok=True)
"""

_REMOTE_DIGEST_READER = r"""
import hashlib
import pathlib
import sys

target = pathlib.Path(sys.argv[1]) / "youtube-cookies.txt"
try:
    print(hashlib.sha256(target.read_bytes()).hexdigest())
except OSError:
    raise SystemExit(20)
"""


class SyncError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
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


def _browser_profile_roots() -> tuple[Path, ...]:
    home = Path.home()
    roots = [
        home / "Library/Application Support/Google/Chrome",
        home / "Library/Application Support/BraveSoftware/Brave-Browser",
        home / "Library/Application Support/Microsoft Edge",
        home / "Library/Application Support/Firefox",
        home / ".config/google-chrome",
        home / ".config/chromium",
        home / ".config/BraveSoftware/Brave-Browser",
        home / ".config/microsoft-edge",
        home / ".mozilla/firefox",
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.extend(
            (
                Path(appdata) / "Google/Chrome",
                Path(appdata) / "Mozilla/Firefox",
                Path(appdata) / "Microsoft/Edge",
            )
        )
    return tuple(root.resolve() for root in roots)


def _reject_browser_profile_source(path: Path) -> None:
    resolved = path.resolve(strict=True)
    for root in _browser_profile_roots():
        if resolved == root or resolved.is_relative_to(root):
            raise SyncError("source must be an explicit exported cookie file, not a browser profile")


def _read_source(path: Path) -> str:
    try:
        source_stat = path.lstat()
    except OSError as exc:
        raise SyncError("source cookie file is not readable") from exc
    if stat.S_ISLNK(source_stat.st_mode) or not stat.S_ISREG(source_stat.st_mode):
        raise SyncError("source must be a regular file, not a symlink")
    if source_stat.st_size < 1 or source_stat.st_size > MAX_COOKIE_BYTES:
        raise SyncError("source cookie file has an invalid size")
    _reject_browser_profile_source(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SyncError("source cookie file is not readable") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SyncError("source cookie file is not valid UTF-8 Netscape text") from exc


def _truth_field(value: str, label: str) -> bool:
    normalized = value.upper()
    if normalized == "TRUE":
        return True
    if normalized == "FALSE":
        return False
    raise SyncError(f"invalid Netscape {label} field")


def _parse_cookie_line(line: str, line_number: int) -> CookieRecord | None:
    if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
        return None
    fields = line.split("\t")
    if len(fields) != 7:
        raise SyncError(f"invalid Netscape cookie record at line {line_number}")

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
        raise SyncError(f"invalid cookie domain at line {line_number}")
    if not cookie_path.startswith("/") or any(character in cookie_path for character in "\r\n"):
        raise SyncError(f"invalid cookie path at line {line_number}")
    if not _COOKIE_NAME_RE.fullmatch(name):
        raise SyncError(f"invalid cookie name at line {line_number}")
    if not value or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise SyncError(f"empty or invalid cookie value at line {line_number}")
    if not expires.isdigit():
        raise SyncError(f"invalid cookie expiry at line {line_number}")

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


def validate_cookie_file(source: Path) -> bytes:
    lines = _read_source(source).splitlines()
    if len(lines) > MAX_COOKIE_LINES:
        raise SyncError("source cookie file contains too many lines")

    now = int(time.time())
    accepted: list[CookieRecord] = []
    auth_names: set[str] = set()
    has_login_info = False
    for line_number, line in enumerate(lines, start=1):
        record = _parse_cookie_line(line, line_number)
        if record is None or not record.youtube:
            continue
        if record.expires and record.expires < now:
            continue
        accepted.append(record)
        if record.name == "LOGIN_INFO":
            has_login_info = True
        if record.name in _AUTH_COOKIE_NAMES:
            auth_names.add(record.name)

    if not accepted:
        raise SyncError("no current youtube.com cookies found")
    if not has_login_info and len(auth_names) < 2:
        raise SyncError("no non-anonymous YouTube login session found")

    output = "# Netscape HTTP Cookie File\n" + "\n".join(record.serialize() for record in accepted) + "\n"
    payload = output.encode("utf-8")
    if len(payload) > MAX_COOKIE_BYTES:
        raise SyncError("filtered cookie file exceeds the size limit")
    return payload


def _secure_directory(path: Path, group_gid: int | None) -> None:
    if path.is_symlink():
        raise SyncError("destination directory must not be a symlink")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise SyncError("destination directory cannot be created") from exc
    path_stat = path.lstat()
    if not stat.S_ISDIR(path_stat.st_mode) or stat.S_ISLNK(path_stat.st_mode):
        raise SyncError("destination path must be a directory")
    if path_stat.st_uid != os.geteuid():
        raise SyncError("destination directory must be owned by the current user")
    if group_gid is not None:
        os.chown(path, -1, group_gid)
        os.chmod(path, 0o750)
        return
    os.chmod(path, 0o700)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def install_local(payload: bytes, output_dir: Path, group_gid: int | None) -> str | None:
    output_dir = output_dir.expanduser()
    _secure_directory(output_dir, group_gid)
    target = output_dir / COOKIE_FILENAME
    descriptor: int | None = None
    temporary_path: Path | None = None
    replaced = False
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".youtube-cookies.", dir=output_dir)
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
        os.replace(temporary_path, target)
        temporary_path = None
        replaced = True
        try:
            _fsync_directory(output_dir)
        except OSError:
            return "local file installed, but directory sync failed; retry is safe"
    except OSError as exc:
        if replaced:
            return "local file installed, but durability could not be confirmed; retry is safe"
        raise SyncError("local cookie update failed before replacement; the previous file was preserved") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return None


def _validate_ssh_options(
    ssh_target: str,
    known_hosts: Path | None,
    remote_dir: str,
) -> tuple[str, Path | None]:
    if not _SSH_TARGET_RE.fullmatch(ssh_target):
        raise SyncError("SSH target must be an explicit host or user@host")
    if not remote_dir.startswith("/") or any(ord(character) < 0x20 for character in remote_dir):
        raise SyncError("remote directory must be an absolute path without control characters")
    if known_hosts is not None:
        known_hosts = known_hosts.expanduser()
        try:
            known_hosts_stat = known_hosts.lstat()
        except OSError as exc:
            raise SyncError("explicit SSH known_hosts file is not readable") from exc
        if stat.S_ISLNK(known_hosts_stat.st_mode) or not stat.S_ISREG(known_hosts_stat.st_mode):
            raise SyncError("explicit SSH known_hosts path must be a regular file")
    return ssh_target, known_hosts


def install_remote(
    payload: bytes,
    *,
    ssh_target: str,
    known_hosts: Path | None,
    remote_dir: str,
    group_gid: int | None,
) -> str | None:
    ssh_target, known_hosts = _validate_ssh_options(ssh_target, known_hosts, remote_dir)
    digest = hashlib.sha256(payload).hexdigest()
    directory_mode = 0o750 if group_gid is not None else 0o700
    file_mode = 0o640 if group_gid is not None else 0o600
    remote_arguments = [
        "python3",
        "-c",
        _REMOTE_INSTALLER,
        digest,
        str(len(payload)),
        remote_dir,
        COOKIE_FILENAME,
        str(group_gid or 0),
        oct(directory_mode),
        oct(file_mode),
    ]
    remote_command = shlex.join(remote_arguments)
    command = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "CheckHostIP=yes",
        "-o",
        "LogLevel=ERROR",
    ]
    if known_hosts is not None:
        command.extend(("-o", f"UserKnownHostsFile={known_hosts}"))
    command.extend(("--", ssh_target, remote_command))
    try:
        return_code, stderr = _run_ssh(command, payload=payload, timeout=SSH_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return_code = 255
        stderr = b""
    if return_code == 0:
        return None
    suffix = _mapped_ssh_failure(return_code, stderr)
    if return_code in {10, 11, 12, 13}:
        raise SyncError(f"{suffix}; the previous remote file was preserved")

    remote_digest = _read_remote_digest(
        ssh_target=ssh_target,
        known_hosts=known_hosts,
        remote_dir=remote_dir,
    )
    if remote_digest == digest:
        if return_code == 14:
            return "remote file installed, but directory sync failed; retry is safe"
        return "remote file installed; SSH acknowledgement was lost, so the result was verified by digest"

    if remote_digest is None:
        raise SyncError(f"remote update outcome is unknown; verify the target before retrying ({suffix})")
    raise SyncError(f"remote target still differs from the submitted session; verify before retrying ({suffix})")


def _run_ssh(command: list[str], *, payload: bytes | None, timeout: float) -> tuple[int, bytes]:
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        result = subprocess.run(
            command,
            input=payload,
            stdout=stdout_file,
            stderr=stderr_file,
            timeout=timeout,
            check=False,
        )
        stderr_file.seek(0)
        stderr = stderr_file.read(4096)
    return result.returncode, stderr


def _read_remote_digest(
    *,
    ssh_target: str,
    known_hosts: Path | None,
    remote_dir: str,
) -> str | None:
    remote_command = shlex.join(("python3", "-c", _REMOTE_DIGEST_READER, remote_dir))
    command = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "CheckHostIP=yes",
        "-o",
        "LogLevel=ERROR",
    ]
    if known_hosts is not None:
        command.extend(("-o", f"UserKnownHostsFile={known_hosts}"))
    command.extend(("--", ssh_target, remote_command))
    try:
        with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=stdout_file,
                stderr=stderr_file,
                timeout=30,
                check=False,
            )
            stdout_file.seek(0)
            output = stdout_file.read(256).decode("ascii", errors="ignore").strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode or len(output) != 64 or any(character not in "0123456789abcdef" for character in output):
        return None
    return output


def _mapped_ssh_failure(return_code: int, stderr: bytes) -> str:
    if return_code in {10}:
        return "remote rejected a truncated or invalid session before replacement"
    if return_code in {11, 12, 13}:
        return "remote update failed before replacement"
    if return_code == 14:
        return "remote replacement completed but directory sync failed"
    if return_code == 20:
        return "remote target could not be read for reconciliation"
    normalized = stderr.decode("utf-8", errors="ignore").lower()
    if "host key verification failed" in normalized:
        return "SSH host key verification failed"
    if "permission denied" in normalized:
        return "SSH authentication failed"
    if "connection refused" in normalized:
        return "SSH connection was refused"
    if "timed out" in normalized or "timeout" in normalized:
        return "SSH connection timed out"
    return f"SSH command failed with exit code {return_code}"


def _positive_gid(value: str) -> int:
    try:
        group_gid = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("group GID must be an integer") from exc
    if group_gid < 1:
        raise argparse.ArgumentTypeError("group GID must be positive")
    return group_gid


def _environment_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


def _environment_text(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _environment_gid() -> int | None:
    value = _environment_text(ENV_GROUP_GID)
    return _positive_gid(value) if value else None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate and atomically install an explicit YouTube Netscape cookie export.",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=_environment_path(ENV_SOURCE),
        help=f"explicit exported Netscape cookie file (env: {ENV_SOURCE})",
    )
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument(
        "--output-dir",
        type=Path,
        default=_environment_path(ENV_LOCAL_DIR),
        help=f"local directory to update (env: {ENV_LOCAL_DIR})",
    )
    destination.add_argument(
        "--ssh-target",
        default=_environment_text(ENV_SSH_TARGET),
        help=f"explicit SSH host or user@host (env: {ENV_SSH_TARGET})",
    )
    parser.add_argument(
        "--ssh-known-hosts",
        type=Path,
        default=_environment_path(ENV_SSH_KNOWN_HOSTS),
        help=f"optional explicit known_hosts file (env: {ENV_SSH_KNOWN_HOSTS})",
    )
    parser.add_argument(
        "--remote-dir",
        default=_environment_text(ENV_REMOTE_DIR),
        help=f"existing absolute remote directory for SSH mode (env: {ENV_REMOTE_DIR})",
    )
    parser.add_argument(
        "--group-gid",
        type=_positive_gid,
        default=_environment_gid(),
        help=f"numeric group GID using 0750/0640 modes (env: {ENV_GROUP_GID})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.source is None:
        parser.error(f"--source or {ENV_SOURCE} is required")
    if args.ssh_target:
        if args.output_dir is not None:
            parser.error("choose exactly one of --output-dir or --ssh-target")
        if args.remote_dir is None:
            parser.error(f"--ssh-target requires --remote-dir or {ENV_REMOTE_DIR}")
    else:
        output_dir = args.output_dir
        if output_dir is None:
            parser.error(f"choose --output-dir or {ENV_LOCAL_DIR}, or configure SSH mode")
        args.ssh_known_hosts = None
        args.remote_dir = None

    try:
        payload = validate_cookie_file(args.source)
        if args.ssh_target:
            warning = install_remote(
                payload,
                ssh_target=args.ssh_target,
                known_hosts=args.ssh_known_hosts,
                remote_dir=args.remote_dir,
                group_gid=args.group_gid,
            )
        else:
            warning = install_local(payload, output_dir, args.group_gid)
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    print(f"YouTube session synced to {COOKIE_FILENAME}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
