"""The managed ActivityWatch downloader: verify first, install atomically."""

import hashlib
import io
import os
import tarfile

import pytest

from system_sl.services import aw_binaries, aw_installer


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _manifest(archive: bytes, inner: dict[str, bytes], archive_sha: str | None = None):
    return {
        "schema": 2,
        "aw_version": "9.9.9",
        "binaries": {
            "x86_64": {
                name: {"sha256": _sha(data), "version": "fake", "size": len(data)}
                for name, data in inner.items()
            }
        },
        "release": {
            "tag": "aw-v9.9.9",
            "assets": {
                "x86_64": {
                    "url": "https://example.invalid/aw-linux-x86_64.tar.gz",
                    "sha256": archive_sha or _sha(archive),
                    "size": len(archive),
                }
            },
        },
    }


@pytest.fixture
def installer_env(tmp_path, monkeypatch):
    monkeypatch.setattr(aw_installer, "arch_key", lambda: "x86_64")
    monkeypatch.setattr(aw_binaries, "arch_key", lambda: "x86_64")
    monkeypatch.setattr(aw_installer.sys, "platform", "linux")
    dest = tmp_path / "bin"
    inner = {"aw-server-rust": b"fake-server", "aw-awatcher": b"fake-watcher"}
    archive = _archive(inner)
    manifest = _manifest(archive, inner)
    progress = []

    def fetcher(url, dest_path, progress_cb=None):
        dest_path.write_bytes(archive)
        if progress_cb:
            progress_cb(len(archive), len(archive))
        return dest_path

    return {
        "dest": dest,
        "inner": inner,
        "archive": archive,
        "manifest": manifest,
        "fetcher": fetcher,
        "progress": progress,
    }


def test_install_happy_path(installer_env):
    env = installer_env

    def progress(done, total):
        env["progress"].append((done, total))

    result = aw_installer.install_aw(
        env["manifest"], fetcher=env["fetcher"], progress_cb=progress, dest_dir=env["dest"]
    )
    assert result["version"] == "9.9.9"
    assert result["arch"] == "x86_64"
    assert env["progress"] == [(len(env["archive"]), len(env["archive"]))]
    for name, data in env["inner"].items():
        installed = env["dest"] / name
        assert installed.read_bytes() == data
        assert os.access(installed, os.X_OK)
    assert (env["dest"] / "manifest.json").is_file()
    assert aw_installer.installed_aw_version(env["dest"]) == "9.9.9"


def test_archive_checksum_mismatch_refused(installer_env):
    env = installer_env
    env["manifest"]["release"]["assets"]["x86_64"]["sha256"] = "f" * 64
    with pytest.raises(aw_installer.AWInstallError, match="checksum mismatch"):
        aw_installer.install_aw(
            env["manifest"], fetcher=env["fetcher"], dest_dir=env["dest"]
        )
    assert not (env["dest"] / "aw-server-rust").exists()


def test_inner_checksum_mismatch_refused(installer_env):
    env = installer_env
    env["manifest"]["binaries"]["x86_64"]["aw-server-rust"]["sha256"] = "f" * 64
    with pytest.raises(aw_installer.AWInstallError, match="Checksum mismatch"):
        aw_installer.install_aw(
            env["manifest"], fetcher=env["fetcher"], dest_dir=env["dest"]
        )
    assert not (env["dest"] / "aw-server-rust").exists()


def test_placeholder_pin_rejected_before_download(installer_env):
    env = installer_env
    called = []

    def fetcher(url, dest_path, progress_cb=None):
        called.append(url)

    env["manifest"]["release"]["assets"]["x86_64"]["sha256"] = "0" * 64
    with pytest.raises(aw_installer.AWInstallError, match="pin a checksum"):
        aw_installer.install_aw(
            env["manifest"], fetcher=fetcher, dest_dir=env["dest"]
        )
    assert called == []


def test_unsafe_tar_member_rejected(installer_env, tmp_path):
    env = installer_env
    evil = _archive({**env["inner"], "../evil": b"owned"})
    env["manifest"] = _manifest(evil, env["inner"])

    def fetcher(url, dest_path, progress_cb=None):
        dest_path.write_bytes(evil)
        return dest_path

    with pytest.raises(aw_installer.AWInstallError, match="Unsafe path"):
        aw_installer.install_aw(
            env["manifest"], fetcher=fetcher, dest_dir=env["dest"]
        )
    assert not (tmp_path / "evil").exists()


def test_missing_binary_in_archive_refused(installer_env):
    env = installer_env
    partial = _archive({"aw-server-rust": b"only-one"})
    env["manifest"] = _manifest(partial, {"aw-server-rust": b"only-one"})

    def fetcher(url, dest_path, progress_cb=None):
        dest_path.write_bytes(partial)
        return dest_path

    with pytest.raises(aw_installer.AWInstallError, match="missing aw-awatcher"):
        aw_installer.install_aw(
            env["manifest"], fetcher=fetcher, dest_dir=env["dest"]
        )
    assert not (env["dest"] / "aw-awatcher").exists()