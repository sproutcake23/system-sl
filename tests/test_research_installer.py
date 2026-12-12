"""Research worker installer (B2): manifest rules and verified install."""

import hashlib
import io
import tarfile

import pytest

from system_sl.services import research_installer as installer


def _manifest(sha="a" * 64, url="https://example.invalid/worker.tar.gz", key="linux_x86_64"):
    return {
        "schema": 2,
        "worker_version": "9.9.9-test",
        "release": {"tag": "research-v9.9.9-test", "assets": {key: {"url": url, "sha256": sha, "size": 123}}},
    }


def test_asset_for_valid_manifest():
    asset = installer.asset_for(_manifest(), key="linux_x86_64")
    assert asset["sha256"] == "a" * 64
    assert asset["size"] == 123


def test_placeholder_hash_fails_closed():
    with pytest.raises(installer.ResearchInstallError, match="checksum"):
        installer.asset_for(_manifest(sha="0" * 64), key="linux_x86_64")


def test_missing_platform_and_http_url_fail():
    with pytest.raises(installer.ResearchInstallError):
        installer.asset_for(_manifest(), key="windows_x86_64")
    with pytest.raises(installer.ResearchInstallError):
        installer.asset_for(_manifest(url="http://example.invalid/w.tar.gz"), key="linux_x86_64")


def test_platform_key_shape():
    key = installer.platform_key()
    assert key.startswith(("linux_", "windows_"))


def _make_worker_archive(tmp_path) -> tuple:
    archive = tmp_path / "worker.tar.gz"
    binary_name = installer.worker_binary_name()
    payload = b"#!/bin/sh\necho worker\n"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(binary_name)
        info.size = len(payload)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(payload))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return archive, digest


def test_ensure_installed_verifies_and_installs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    archive, digest = _make_worker_archive(tmp_path)
    manifest = _manifest(sha=digest)

    downloads = []

    def fake_download(url, dest, progress_cb=None, cancel_event=None):
        downloads.append(url)
        dest.write_bytes(archive.read_bytes())
        if progress_cb:
            progress_cb(10, 10)
        return dest

    monkeypatch.setattr(installer, "download", fake_download)
    installed = installer.ensure_installed(manifest=manifest)
    assert installed.is_file()
    assert installed.read_bytes().startswith(b"#!/bin/sh")
    assert installer.installed_worker_path(manifest) == installed

    # Second call is a no-op: installed worker is reused.
    again = installer.ensure_installed(manifest=manifest)
    assert again == installed
    assert len(downloads) == 1


def test_ensure_installed_rejects_bad_checksum(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    archive, _ = _make_worker_archive(tmp_path)

    def fake_download(url, dest, progress_cb=None, cancel_event=None):
        dest.write_bytes(archive.read_bytes())
        return dest

    monkeypatch.setattr(installer, "download", fake_download)
    with pytest.raises(installer.ResearchInstallError, match="checksum"):
        installer.ensure_installed(manifest=_manifest(sha="b" * 64))
    assert installer.installed_worker_path(_manifest(sha="b" * 64)) is None


def test_extract_strips_path_traversal(tmp_path):
    archive = tmp_path / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in (("../evil.txt", b"evil"), ("ok.txt", b"ok")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    dest = tmp_path / "out"
    installer._safe_extract(archive, dest)
    assert (dest / "ok.txt").is_file()
    assert not (tmp_path / "evil.txt").exists()

def test_extract_preserves_executable_bits_without_setuid(tmp_path):
    import stat as stat_mod

    archive = tmp_path / "modes.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, mode in (
            ("playwright/driver/node", 0o755),
            ("sneaky", 0o4755),
            ("data.txt", 0o644),
        ):
            info = tarfile.TarInfo(name)
            info.size = 1
            info.mode = mode
            tar.addfile(info, io.BytesIO(b"x"))
    dest = tmp_path / "out"
    installer._safe_extract(archive, dest)
    node_mode = (dest / "playwright/driver/node").stat().st_mode
    assert node_mode & stat_mod.S_IXUSR
    sneaky_mode = (dest / "sneaky").stat().st_mode
    assert not sneaky_mode & stat_mod.S_ISUID


class _FakeHTTPResponse:
    def __init__(self, chunks, status=200, total=None, stall_after=False):
        self._chunks = list(chunks)
        self.status = status
        self.headers = {"Content-Length": str(total)} if total is not None else {}
        self._stall_after = stall_after

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, _n=-1):
        if self._stall_after and not self._chunks:
            self._stall_after = False
            raise TimeoutError("read timed out")
        if self._chunks:
            return self._chunks.pop(0)
        return b""


def test_download_resumes_after_stall(tmp_path, monkeypatch):
    data = b"0123456789"
    responses = [
        _FakeHTTPResponse([data[:4]], status=200, total=len(data), stall_after=True),
        _FakeHTTPResponse([data[4:]], status=206, total=len(data) - 4),
    ]
    seen_ranges = []

    def fake_urlopen(request, timeout=None):
        seen_ranges.append(request.headers.get("Range"))
        return responses.pop(0)

    monkeypatch.setattr(installer.urllib.request, "urlopen", fake_urlopen)
    dest = tmp_path / "worker.tar.gz"
    progress = []
    installer.download(
        "https://example.invalid/worker.tar.gz",
        dest,
        progress_cb=lambda done, total: progress.append(done),
    )
    assert dest.read_bytes() == data
    assert seen_ranges[0] is None
    assert seen_ranges[1] == "bytes=4-"
    assert progress[-1] == len(data)
