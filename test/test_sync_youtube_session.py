from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "sync_youtube_session.py"
LAUNCHER = REPO_ROOT / "scripts" / "sync-youtube-session"
SPEC = importlib.util.spec_from_file_location("sync_youtube_session", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
SYNC_MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SYNC_MODULE
SPEC.loader.exec_module(SYNC_MODULE)

VALID_COOKIES = """# Netscape HTTP Cookie File
.youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\tsid-secret
#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t4102444800\tHSID\thsid-secret
.example.com\tTRUE\t/\tTRUE\t4102444800\tSID\tforeign-secret
"""


def run_sync(*arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, SCRIPT, *arguments],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        check=False,
    )


def fake_ssh(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from pathlib import Path

arguments = sys.argv[1:]
Path(os.environ["FAKE_SSH_LOG"]).write_text(json.dumps(arguments), encoding="utf-8")
if os.environ.get("FAKE_SSH_HOST_KEY_FAILURE") == "1":
    print("Host key verification failed.", file=sys.stderr)
    raise SystemExit(255)
separator = arguments.index("--")
command = arguments[separator + 2]
payload = sys.stdin.buffer.read()
if os.environ.get("FAKE_SSH_TRUNCATE") == "1":
    payload = payload[:-5]
result = subprocess.run(["/bin/sh", "-c", command], input=payload)
marker = Path(os.environ["FAKE_SSH_LOG"]).with_suffix(".post-replace")
if result.returncode == 0 and not marker.exists():
    marker.write_text("remote replacement completed\\n", encoding="utf-8")
    if os.environ.get("FAKE_SSH_POST_REPLACE") == "fsync":
        raise SystemExit(14)
    if os.environ.get("FAKE_SSH_POST_REPLACE") == "lost-ack":
        raise SystemExit(255)
raise SystemExit(result.returncode)
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


class TestSyncYoutubeSession:
    def test_local_sync_filters_youtube_and_uses_private_permissions(self, tmp_path: Path) -> None:
        source = tmp_path / "youtube-export.txt"
        source.write_text(VALID_COOKIES, encoding="utf-8")
        output_dir = tmp_path / "session"

        result = run_sync("--source", str(source), "--output-dir", str(output_dir))

        assert result.returncode == 0, result.stderr.decode()
        payload = (output_dir / "youtube-cookies.txt").read_text(encoding="utf-8")
        assert "SID\tsid-secret" in payload
        assert "#HttpOnly_.youtube.com" in payload
        assert "foreign-secret" not in payload
        assert "sid-secret" not in result.stdout.decode() + result.stderr.decode()
        assert stat.S_IMODE(output_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((output_dir / "youtube-cookies.txt").stat().st_mode) == 0o600

    def test_group_mode_uses_read_only_group_contract(self, tmp_path: Path) -> None:
        source = tmp_path / "youtube-export.txt"
        source.write_text(VALID_COOKIES, encoding="utf-8")
        output_dir = tmp_path / "session"

        result = run_sync(
            "--source",
            str(source),
            "--output-dir",
            str(output_dir),
            "--group-gid",
            str(os.getgid()),
        )

        assert result.returncode == 0, result.stderr.decode()
        assert stat.S_IMODE(output_dir.stat().st_mode) == 0o750
        payload_path = output_dir / "youtube-cookies.txt"
        assert stat.S_IMODE(payload_path.stat().st_mode) == 0o640
        assert payload_path.stat().st_gid == os.getgid()

    def test_anonymous_or_malformed_source_preserves_previous_session(self, tmp_path: Path) -> None:
        source = tmp_path / "youtube-export.txt"
        source.write_text(VALID_COOKIES, encoding="utf-8")
        output_dir = tmp_path / "session"
        first = run_sync("--source", str(source), "--output-dir", str(output_dir))
        assert first.returncode == 0, first.stderr.decode()
        target = output_dir / "youtube-cookies.txt"
        previous = target.read_bytes()

        source.write_text(
            "# Netscape HTTP Cookie File\n"
            ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tPREF\tvisitor\n"
            ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tYSC\tvisitor\n",
            encoding="utf-8",
        )
        anonymous = run_sync("--source", str(source), "--output-dir", str(output_dir))
        assert anonymous.returncode != 0
        assert target.read_bytes() == previous

        source.write_text(".youtube.com\tTRUE\tbroken-record\n", encoding="utf-8")
        malformed = run_sync("--source", str(source), "--output-dir", str(output_dir))
        assert malformed.returncode != 0
        assert target.read_bytes() == previous

    def test_local_fsync_failure_reports_installed_file_not_false_old_file_guarantee(
        self,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "session"
        first_payload = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\told\n"
        new_payload = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\tnew\n"
        assert SYNC_MODULE.install_local(first_payload, output_dir, None) is None

        with patch.object(SYNC_MODULE, "_fsync_directory", side_effect=OSError("injected")):
            warning = SYNC_MODULE.install_local(new_payload, output_dir, None)

        assert warning is not None
        assert "installed" in warning
        assert (output_dir / "youtube-cookies.txt").read_bytes() == new_payload

        replay = SYNC_MODULE.install_local(new_payload, output_dir, None)

        assert replay is None
        assert (output_dir / "youtube-cookies.txt").read_bytes() == new_payload

    def test_browser_profile_and_source_symlink_are_rejected(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        browser_cookie = home / "Library/Application Support/Google/Chrome/Default/Cookies"
        browser_cookie.parent.mkdir(parents=True)
        browser_cookie.write_text(VALID_COOKIES, encoding="utf-8")
        environment = dict(os.environ)
        environment["HOME"] = str(home)

        browser = run_sync(
            "--source",
            str(browser_cookie),
            "--output-dir",
            str(tmp_path / "session-browser"),
            env=environment,
        )
        assert browser.returncode != 0
        assert b"browser profile" in browser.stderr

        exported = tmp_path / "exported.txt"
        exported.write_text(VALID_COOKIES, encoding="utf-8")
        linked = tmp_path / "linked.txt"
        linked.symlink_to(exported)
        symlink = run_sync(
            "--source",
            str(linked),
            "--output-dir",
            str(tmp_path / "session-symlink"),
        )
        assert symlink.returncode != 0
        assert b"symlink" in symlink.stderr

    def test_ssh_sync_uses_stdin_known_hosts_and_interruption_preserves_old(
        self,
        tmp_path: Path,
    ) -> None:
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_ssh(fake_bin / "ssh")
        source = tmp_path / "youtube-export.txt"
        source.write_text(VALID_COOKIES, encoding="utf-8")
        known_hosts = tmp_path / "known_hosts"
        known_hosts.write_text("example.invalid ssh-ed25519 AAAATEST\n", encoding="utf-8")
        remote_dir = tmp_path / "remote-session"
        remote_dir.mkdir(mode=0o700)
        log = tmp_path / "ssh-arguments.json"
        environment = dict(os.environ)
        environment["PATH"] = f"{fake_bin}:{Path(sys.executable).parent}:{environment['PATH']}"
        environment["FAKE_SSH_LOG"] = str(log)

        result = run_sync(
            "--source",
            str(source),
            "--ssh-target",
            "deploy@example.invalid",
            "--ssh-known-hosts",
            str(known_hosts),
            "--remote-dir",
            str(remote_dir),
            env=environment,
        )

        assert result.returncode == 0, result.stderr.decode()
        target = remote_dir / "youtube-cookies.txt"
        first_payload = target.read_bytes()
        assert b"sid-secret" in first_payload
        ssh_arguments = json.loads(log.read_text(encoding="utf-8"))
        assert "BatchMode=yes" in ssh_arguments
        assert "StrictHostKeyChecking=yes" in ssh_arguments
        assert f"UserKnownHostsFile={known_hosts}" in ssh_arguments
        assert "sid-secret" not in json.dumps(ssh_arguments)

        source.write_text(VALID_COOKIES.replace("sid-secret", "new-sid-secret"), encoding="utf-8")
        environment["FAKE_SSH_TRUNCATE"] = "1"
        interrupted = run_sync(
            "--source",
            str(source),
            "--ssh-target",
            "deploy@example.invalid",
            "--ssh-known-hosts",
            str(known_hosts),
            "--remote-dir",
            str(remote_dir),
            env=environment,
        )

        assert interrupted.returncode != 0
        assert target.read_bytes() == first_payload

    def test_environment_defaults_support_single_command_without_explicit_known_hosts(
        self,
        tmp_path: Path,
    ) -> None:
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_ssh(fake_bin / "ssh")
        source = tmp_path / "youtube-export.txt"
        source.write_text(VALID_COOKIES, encoding="utf-8")
        remote_dir = tmp_path / "remote-session"
        remote_dir.mkdir(mode=0o700)
        log = tmp_path / "ssh-arguments.json"
        environment = dict(os.environ)
        environment.update(
            {
                "PATH": f"{fake_bin}:{Path(sys.executable).parent}:{environment['PATH']}",
                "FAKE_SSH_LOG": str(log),
                "PARSEHUB_YOUTUBE_SESSION_SOURCE": str(source),
                "PARSEHUB_YOUTUBE_SESSION_DIR": "",
                "PARSEHUB_YOUTUBE_SESSION_GID": str(os.getgid()),
                "PARSEHUB_YOUTUBE_SSH_TARGET": "deploy@example.invalid",
                "PARSEHUB_YOUTUBE_SSH_KNOWN_HOSTS": "",
                "PARSEHUB_YOUTUBE_REMOTE_DIR": str(remote_dir),
            }
        )

        result = run_sync(env=environment)

        assert result.returncode == 0, result.stderr.decode()
        target = remote_dir / "youtube-cookies.txt"
        assert b"sid-secret" in target.read_bytes()
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
        ssh_arguments = json.loads(log.read_text(encoding="utf-8"))
        assert "StrictHostKeyChecking=yes" in ssh_arguments
        assert "BatchMode=yes" in ssh_arguments
        assert not any(str(argument).startswith("UserKnownHostsFile=") for argument in ssh_arguments)

    @pytest.mark.parametrize("post_replace_mode", ["fsync", "lost-ack"])
    def test_remote_post_replace_failure_is_reconciled_by_digest(
        self,
        tmp_path: Path,
        post_replace_mode: str,
    ) -> None:
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_ssh(fake_bin / "ssh")
        source = tmp_path / "youtube-export.txt"
        source.write_text(VALID_COOKIES, encoding="utf-8")
        remote_dir = tmp_path / "remote-session"
        remote_dir.mkdir(mode=0o700)
        environment = dict(os.environ)
        environment.update(
            {
                "PATH": f"{fake_bin}:{Path(sys.executable).parent}:{environment['PATH']}",
                "FAKE_SSH_LOG": str(tmp_path / "ssh-arguments.json"),
                "FAKE_SSH_POST_REPLACE": post_replace_mode,
            }
        )
        arguments = (
            "--source",
            str(source),
            "--ssh-target",
            "deploy@example.invalid",
            "--remote-dir",
            str(remote_dir),
        )
        first = run_sync(*arguments, env={**environment, "FAKE_SSH_POST_REPLACE": ""})
        assert first.returncode == 0, first.stderr.decode()
        Path(environment["FAKE_SSH_LOG"]).with_suffix(".post-replace").unlink()
        source.write_text(VALID_COOKIES.replace("sid-secret", "new-sid-secret"), encoding="utf-8")

        result = run_sync(*arguments, env=environment)

        assert result.returncode == 0, result.stderr.decode()
        assert b"warning:" in result.stderr
        assert b"new-sid-secret" in (remote_dir / "youtube-cookies.txt").read_bytes()

        replay = run_sync(*arguments, env={**environment, "FAKE_SSH_POST_REPLACE": ""})

        assert replay.returncode == 0, replay.stderr.decode()
        assert b"warning:" not in replay.stderr
        assert b"new-sid-secret" in (remote_dir / "youtube-cookies.txt").read_bytes()

    def test_ssh_failure_reason_is_mapped_without_raw_stderr(
        self,
        tmp_path: Path,
    ) -> None:
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_ssh(fake_bin / "ssh")
        source = tmp_path / "youtube-export.txt"
        source.write_text(VALID_COOKIES, encoding="utf-8")
        remote_dir = tmp_path / "remote-session"
        remote_dir.mkdir(mode=0o700)
        environment = dict(os.environ)
        environment.update(
            {
                "PATH": f"{fake_bin}:{Path(sys.executable).parent}:{environment['PATH']}",
                "FAKE_SSH_LOG": str(tmp_path / "ssh-arguments.json"),
                "FAKE_SSH_HOST_KEY_FAILURE": "1",
            }
        )

        result = run_sync(
            "--source",
            str(source),
            "--ssh-target",
            "deploy@example.invalid",
            "--remote-dir",
            str(remote_dir),
            env=environment,
        )

        assert result.returncode != 0
        assert b"SSH host key verification failed" in result.stderr
        assert b"Host key verification failed." not in result.stderr

    def test_launcher_is_executable(self) -> None:
        assert LAUNCHER.stat().st_mode & stat.S_IXUSR
        result = subprocess.run(
            [str(LAUNCHER), "--help"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0
