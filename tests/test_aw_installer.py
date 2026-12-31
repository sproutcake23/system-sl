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

def _zip(files: dict[str, bytes]) -> bytes:
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _windows_inner() -> dict[str, bytes]:
    return {
        "aw-server-rust/aw-server-rust.exe": b"MZ-server",
        "aw-watcher-window/aw-watcher-window.exe": b"MZ-window",
        "aw-watcher-window/runtime.dll": b"window-runtime",
        "aw-watcher-afk/aw-watcher-afk.exe": b"MZ-afk",
        "aw-watcher-afk/runtime.dll": b"afk-runtime",
    }


def _windows_manifest(archive: bytes, inner: dict[str, bytes] | None = None):
    inner = inner if inner is not None else _windows_inner()
    components = {
        "aw-server-rust.exe": "aw-server-rust",
        "aw-watcher-window.exe": "aw-watcher-window",
        "aw-watcher-afk.exe": "aw-watcher-afk",
    }
    entries = {}
    for name, component in components.items():
        files = {
            path.split("/", 1)[1]: _sha(data)
            for path, data in inner.items()
            if path.startswith(component + "/")
        }
        entries[name] = {
            "sha256": _sha(inner[f"{component}/{name}"]),
            "version": f"{name} 0.14.6",
            "size": len(inner[f"{component}/{name}"]),
            "files": files,
        }
    return {
        "schema": 2,
        "windows": {
            "aw_version": "0.14.6",
            "binaries": {"x86_64": entries},
            "release": {
                "tag": "aw-v1.0.0",
                "assets": {
                    "x86_64": {
                        "url": "https://example.invalid/aw-windows-x86_64.zip",
                        "sha256": _sha(archive),
                        "size": len(archive),
                    }
                },
            },
        },
    }


@pytest.fixture
def windows_installer_env(tmp_path, monkeypatch):
    from system_sl.services import aw_daemon

    monkeypatch.setattr(aw_installer, "arch_key", lambda: "x86_64")
    monkeypatch.setattr(aw_binaries, "arch_key", lambda: "x86_64")
    monkeypatch.setattr(aw_installer.sys, "platform", "win32")
    inner = _windows_inner()
    archive = _zip(inner)
    manifest = _windows_manifest(archive, inner)
    dest = tmp_path / "bin"
    stopped = []
    monkeypatch.setattr(
        aw_daemon,
        "stop_background_process",
        lambda *args, **kwargs: stopped.append(True) or True,
    )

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
        "stopped": stopped,
    }


def test_windows_install_happy_path(windows_installer_env):
    env = windows_installer_env
    result = aw_installer.install_aw(
        env["manifest"], fetcher=env["fetcher"], dest_dir=env["dest"]
    )
    assert result["platform"] == "windows"
    assert result["version"] == "0.14.6"
    assert result["binaries"] == list(aw_binaries.WINDOWS_BINARY_NAMES)
    for path, data in env["inner"].items():
        assert (env["dest"] / path).read_bytes() == data
    assert aw_installer.installed_aw_version(env["dest"]) == "0.14.6"
    assert env["stopped"]


def test_windows_failed_update_keeps_existing_components(windows_installer_env):
    env = windows_installer_env
    aw_installer.install_aw(
        env["manifest"], fetcher=env["fetcher"], dest_dir=env["dest"]
    )
    existing = env["dest"] / "aw-watcher-window" / "runtime.dll"
    original = existing.read_bytes()

    bad_inner = _windows_inner()
    bad_inner["aw-watcher-window/runtime.dll"] = b"corrupted-update"
    bad_archive = _zip(bad_inner)
    bad_manifest = _windows_manifest(bad_archive, env["inner"])

    def bad_fetcher(url, dest_path, progress_cb=None):
        dest_path.write_bytes(bad_archive)
        return dest_path

    with pytest.raises(aw_installer.AWInstallError, match="runtime file"):
        aw_installer.install_aw(
            bad_manifest, fetcher=bad_fetcher, dest_dir=env["dest"]
        )
    assert existing.read_bytes() == original
    assert not list(env["dest"].glob(".*.new"))


def test_windows_missing_runtime_file_refused(windows_installer_env):
    env = windows_installer_env
    missing = {k: v for k, v in env["inner"].items() if k != "aw-watcher-afk/runtime.dll"}
    archive = _zip(missing)
    manifest = _windows_manifest(archive, env["inner"])

    def fetcher(url, dest_path, progress_cb=None):
        dest_path.write_bytes(archive)
        return dest_path

    with pytest.raises(aw_installer.AWInstallError, match="missing aw-watcher-afk.exe runtime file"):
        aw_installer.install_aw(manifest, fetcher=fetcher, dest_dir=env["dest"])
    assert not (env["dest"] / "aw-server-rust").exists()


@pytest.mark.parametrize("evil_name", ["../evil", "C:/evil", "aw-server-rust/../../evil", "aw-server-rust\\..\\..\\evil"])
def test_windows_zip_unsafe_paths_refused(windows_installer_env, tmp_path, evil_name):
    env = windows_installer_env
    evil_inner = {**env["inner"], evil_name: b"owned"}
    archive = _zip(evil_inner)
    manifest = _windows_manifest(archive, env["inner"])

    def fetcher(url, dest_path, progress_cb=None):
        dest_path.write_bytes(archive)
        return dest_path

    with pytest.raises(aw_installer.AWInstallError, match="Unsafe path"):
        aw_installer.install_aw(manifest, fetcher=fetcher, dest_dir=env["dest"])
    assert not (tmp_path / "evil").exists()


def test_windows_zip_symlink_refused(windows_installer_env):
    import stat
    import zipfile

    env = windows_installer_env
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        info = zipfile.ZipInfo("aw-server-rust/aw-server-rust.exe")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "MZ-server")
    archive = buffer.getvalue()
    manifest = _windows_manifest(archive, env["inner"])

    def fetcher(url, dest_path, progress_cb=None):
        dest_path.write_bytes(archive)
        return dest_path

    with pytest.raises(aw_installer.AWInstallError, match="Unsupported entry"):
        aw_installer.install_aw(manifest, fetcher=fetcher, dest_dir=env["dest"])


def test_windows_zip_incorrect_archive_checksum_refused(windows_installer_env):
    env = windows_installer_env
    env["manifest"]["windows"]["release"]["assets"]["x86_64"]["sha256"] = "f" * 64
    with pytest.raises(aw_installer.AWInstallError, match="checksum mismatch"):
        aw_installer.install_aw(
            env["manifest"], fetcher=env["fetcher"], dest_dir=env["dest"]
        )
    assert not env["dest"].exists() or not any(env["dest"].iterdir())


def test_download_http_error_names_status_and_url(tmp_path, monkeypatch):
    import urllib.error

    def fail(*args, **kwargs):
        raise urllib.error.HTTPError(
            "https://example.invalid/aw-windows-x86_64.zip",
            404,
            "Not Found",
            {},
            None,
        )

    monkeypatch.setattr(aw_installer.urllib.request, "urlopen", fail)
    with pytest.raises(aw_installer.AWInstallError) as excinfo:
        aw_installer.download(
            "https://example.invalid/aw-windows-x86_64.zip", tmp_path / "out.zip"
        )
    message = str(excinfo.value)
    assert "HTTP 404 Not Found" in message
    assert "https://example.invalid/aw-windows-x86_64.zip" in message
