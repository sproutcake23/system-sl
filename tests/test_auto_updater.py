"""Auto-updater safety: archive extraction and fail-closed checksums."""

import hashlib
import io
import os
import stat
import tarfile
import zipfile

import pytest

from system_sl.utils.auto_updater import (
    _checked_tar_members,
    _safe_extract_tar,
    _safe_extract_zip,
    checksum_failure,
    extract_binary,
)


def _write_zip(tmp_path, member: str, payload: bytes = b"payload") -> zipfile.ZipFile:
    path = tmp_path / "update.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, payload)
    return zipfile.ZipFile(path, "r")


def test_zip_slip_parent_path_is_rejected(tmp_path):
    archive = _write_zip(tmp_path, "../escaped.txt")
    dest = tmp_path / "dest"
    dest.mkdir()

    with archive:
        with pytest.raises(ValueError):
            _safe_extract_zip(archive, dest)

    assert not (tmp_path / "escaped.txt").exists()


def test_zip_slip_absolute_path_is_rejected(tmp_path):
    archive = _write_zip(tmp_path, "/tmp/escaped.txt")
    dest = tmp_path / "dest"
    dest.mkdir()

    with archive:
        with pytest.raises(ValueError):
            _safe_extract_zip(archive, dest)


def test_zip_slip_symlink_is_rejected(tmp_path):
    path = tmp_path / "update.zip"
    with zipfile.ZipFile(path, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")

    dest = tmp_path / "dest"
    dest.mkdir()
    with zipfile.ZipFile(path, "r") as archive:
        with pytest.raises(ValueError):
            _safe_extract_zip(archive, dest)

    assert not (dest / "link").exists()


def test_normal_member_is_extracted(tmp_path):
    archive = _write_zip(tmp_path, "folder/system-sl", b"binary")
    dest = tmp_path / "dest"
    dest.mkdir()

    with archive:
        _safe_extract_zip(archive, dest)

    assert (dest / "folder" / "system-sl").read_bytes() == b"binary"


def test_missing_checksums_asset_fails_closed(tmp_path):
    archive = tmp_path / "asset.zip"
    archive.write_bytes(b"download")

    failure = checksum_failure(archive, "asset.zip", None)

    assert failure is not None
    assert "no checksums" in failure
    assert "Refusing" in failure


def test_asset_without_checksum_entry_fails_closed(tmp_path):
    archive = tmp_path / "asset.zip"
    archive.write_bytes(b"download")

    failure = checksum_failure(archive, "asset.zip", "deadbeef  other.zip\n")

    assert failure is not None
    assert "no checksum entry" in failure


def test_matching_checksum_passes(tmp_path):
    archive = tmp_path / "asset.zip"
    archive.write_bytes(b"download")
    digest = hashlib.sha256(b"download").hexdigest()

    assert checksum_failure(archive, "asset.zip", f"{digest}  asset.zip\n") is None


def test_mismatched_checksum_fails_closed(tmp_path):
    archive = tmp_path / "asset.zip"
    archive.write_bytes(b"download")
    wrong = hashlib.sha256(b"something else").hexdigest()

    failure = checksum_failure(archive, "asset.zip", f"{wrong}  asset.zip\n")

    assert failure is not None
    assert "mismatch" in failure


# --- tar extraction -----------------------------------------------------------


def _member(name, kind=tarfile.REGTYPE, payload=b"payload", linkname="", mode=0o644):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.linkname = linkname
    data = None
    if kind == tarfile.REGTYPE:
        info.size = len(payload)
        data = io.BytesIO(payload)
    return info, data


def _write_tar(tmp_path, *members):
    path = tmp_path / "update.tar.xz"
    with tarfile.open(path, "w:xz") as tf:
        for info, data in members:
            tf.addfile(info, data)
    return path


@pytest.fixture(params=["filter", "manual"])
def tar_mode(request, monkeypatch):
    """Run each tar test with tarfile's data filter and with the manual checks."""
    if request.param == "manual":
        monkeypatch.delattr(tarfile, "data_filter", raising=False)
    elif not hasattr(tarfile, "data_filter"):
        pytest.skip("tarfile data filter unavailable on this interpreter")
    return request.param


# Factories: each member carries a one-shot payload stream.
_MALICIOUS = {
    "parent": lambda: [_member("../escaped.txt")],
    "absolute": lambda: [_member("/tmp/escaped.txt")],
    "nested_parent": lambda: [_member("folder/../../escaped.txt")],
    "symlink_absolute": lambda: [_member("link", tarfile.SYMTYPE, linkname="/etc/passwd")],
    "symlink_parent": lambda: [_member("link", tarfile.SYMTYPE, linkname="../../outside")],
    "hardlink_parent": lambda: [_member("hard", tarfile.LNKTYPE, linkname="../outside")],
    "chardev": lambda: [_member("dev", tarfile.CHRTYPE)],
    "blockdev": lambda: [_member("blk", tarfile.BLKTYPE)],
    "fifo": lambda: [_member("pipe", tarfile.FIFOTYPE)],
}


@pytest.mark.parametrize("case", sorted(_MALICIOUS))
def test_tar_escape_is_rejected(tmp_path, tar_mode, case):
    path = _write_tar(tmp_path, *_MALICIOUS[case]())
    dest = tmp_path / "dest"
    dest.mkdir()

    with tarfile.open(path, "r:xz") as archive:
        if tar_mode == "filter" and case == "absolute":
            # The data filter strips the leading "/" and keeps it inside dest.
            _safe_extract_tar(archive, dest)
            assert (dest / "tmp" / "escaped.txt").is_file()
        else:
            with pytest.raises((ValueError, tarfile.TarError)):
                _safe_extract_tar(archive, dest)

    assert not (tmp_path / "escaped.txt").exists()
    assert not (tmp_path / "outside").exists()


def test_manual_check_rejects_before_writing_anything(tmp_path):
    path = _write_tar(
        tmp_path, _member("folder/system-sl", payload=b"ok"), _member("../escaped.txt")
    )
    dest = tmp_path / "dest"
    dest.mkdir()
    with tarfile.open(path, "r:xz") as archive:
        with pytest.raises(ValueError):
            _checked_tar_members(archive, dest)
    assert list(dest.iterdir()) == []


def test_tar_normal_archive_is_extracted(tmp_path, tar_mode):
    path = _write_tar(
        tmp_path,
        _member("system-sl-linux", tarfile.DIRTYPE, mode=0o755),
        _member("system-sl-linux/system-sl", payload=b"binary", mode=0o755),
        _member("system-sl-linux/current", tarfile.SYMTYPE, linkname="system-sl"),
    )
    dest = tmp_path / "dest"
    dest.mkdir()

    binary = extract_binary(path, dest)

    assert binary == dest / "system-sl-linux" / "system-sl"
    assert binary.read_bytes() == b"binary"
    assert (dest / "system-sl-linux" / "current").resolve() == binary.resolve()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_manual_tar_clears_setuid(tmp_path, monkeypatch):
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    path = _write_tar(tmp_path, _member("system-sl", payload=b"x", mode=0o4755))
    dest = tmp_path / "dest"
    dest.mkdir()

    extract_binary(path, dest)

    assert not (dest / "system-sl").stat().st_mode & stat.S_ISUID


# --- update check/download flow and settings ----------------------------------

import json
import threading
import time
from pathlib import Path

import requests as _requests

from system_sl.utils import auto_updater as au


def test_download_asset_streams_progress(monkeypatch, tmp_path):
    class FakeResponse:
        headers = {"Content-Length": "10"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=64 * 1024):
            yield b"12345"
            yield b"67890"

    monkeypatch.setattr(_requests, "get", lambda *a, **k: FakeResponse())
    seen = []
    path = au.download_asset(
        "https://example.test/update.bin",
        tmp_path,
        progress_cb=lambda done, total: seen.append((done, total)),
    )
    assert path.name == "update.bin"
    assert path.read_bytes() == b"1234567890"
    assert seen[0] == (0, 10)
    assert seen[-1] == (10, 10)
    assert seen == sorted(seen)


def test_download_asset_cancel_raises(tmp_path):
    class FakeResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=64 * 1024):
            yield b"chunk"

    class FakeRequests:
        @staticmethod
        def get(*args, **kwargs):
            return FakeResponse()

    import requests as real_requests

    original = real_requests.get
    real_requests.get = FakeRequests.get
    try:
        event = threading.Event()
        event.set()
        with pytest.raises(au.UpdateCancelled):
            au.download_asset("https://example.test/a.bin", tmp_path, cancel_event=event)
    finally:
        real_requests.get = original


def test_check_thread_force_bypasses_throttle(monkeypatch):
    monkeypatch.setattr(au, "get_current_version", lambda: "1.0.0")
    monkeypatch.setattr(au, "_load_last_check_time", lambda: time.time())
    saved = []
    monkeypatch.setattr(au, "_save_last_check_time", lambda: saved.append(True))
    release = {"tag_name": "v2.0.0", "html_url": "https://example.test", "assets": []}
    monkeypatch.setattr(au, "get_latest_release_info", lambda: release)

    found = []
    thread = au.UpdateCheckThread(force=True)
    thread.update_found.connect(found.append)
    thread.run()

    assert found == [release]
    assert saved


def test_check_thread_throttled_skips(monkeypatch):
    monkeypatch.setattr(au, "_load_last_check_time", lambda: time.time())
    monkeypatch.setattr(au, "get_latest_release_info", lambda: (_ for _ in ()).throw(AssertionError()))
    skipped = []
    thread = au.UpdateCheckThread(force=False)
    thread.skipped.connect(lambda: skipped.append(True))
    thread.run()
    assert skipped


def test_check_thread_up_to_date(monkeypatch):
    monkeypatch.setattr(au, "get_current_version", lambda: "1.0.0")
    monkeypatch.setattr(au, "_load_last_check_time", lambda: 0)
    monkeypatch.setattr(au, "_save_last_check_time", lambda: None)
    monkeypatch.setattr(au, "get_latest_release_info", lambda: {"tag_name": "v1.0.0", "assets": []})
    versions = []
    thread = au.UpdateCheckThread(force=True)
    thread.up_to_date.connect(versions.append)
    thread.run()
    assert versions == ["1.0.0"]


def test_check_thread_reports_network_failure(monkeypatch):
    monkeypatch.setattr(au, "_load_last_check_time", lambda: 0)
    monkeypatch.setattr(au, "_save_last_check_time", lambda: None)
    def boom():
        raise _requests.RequestException("offline")
    monkeypatch.setattr(au, "get_latest_release_info", boom)
    errors = []
    thread = au.UpdateCheckThread(force=True)
    thread.check_failed.connect(errors.append)
    thread.run()
    assert errors and "offline" in errors[0]


def test_download_thread_emits_progress_and_success(monkeypatch, tmp_path):
    monkeypatch.setattr(au, "get_current_version", lambda: "1.0.0")
    asset = {"name": "system-sl-2.0.0-x86_64.AppImage", "browser_download_url": "https://example.test/a"}
    release = {"tag_name": "v2.0.0", "assets": [asset], "html_url": "https://example.test"}
    appimage = tmp_path / "system-sl-1.0.0-x86_64.AppImage"
    appimage.write_bytes(b"old")
    staged = []

    monkeypatch.setattr(au, "get_platform_asset", lambda assets: asset)
    monkeypatch.setattr(au, "running_appimage", lambda: appimage)
    monkeypatch.setattr(au, "download_asset", lambda url, d, progress_cb=None, cancel_event=None: (progress_cb(5, 10) if progress_cb else None) or tmp_path / "asset")
    (tmp_path / "asset").write_bytes(b"new")
    monkeypatch.setattr(au, "find_checksums_asset", lambda assets: {"name": "checksums.txt", "browser_download_url": "https://example.test/c"})
    monkeypatch.setattr(au, "find_signature_asset", lambda assets, c: None)
    monkeypatch.setattr(au, "signature_failure", lambda checksums, sig: None)
    monkeypatch.setattr(au, "checksum_failure", lambda path, name, text: None)
    monkeypatch.setattr(au, "stage_appimage_update", lambda archive, current: staged.append((archive, current)))

    class FakeResp:
        content = b"checksum  system-sl-2.0.0-x86_64.AppImage\n"
        def raise_for_status(self):
            pass
    monkeypatch.setattr(_requests, "get", lambda *a, **k: FakeResp())

    completed = []
    bytes_seen = []
    thread = au.UpdateDownloadThread(release)
    thread.bytes_progress.connect(lambda d, t: bytes_seen.append((d, t)))
    thread.update_complete.connect(lambda ok, msg: completed.append((ok, msg)))
    thread.run()

    assert staged and staged[0][1] == appimage
    assert completed and completed[0][0] is True
    assert "downloaded" in completed[0][1]
    assert bytes_seen == [(5, 10)]


def test_write_settings_merges_atomically(monkeypatch, tmp_path):
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(au, "_settings_path", lambda: settings_path)
    au._write_settings({"a": 1})
    au._write_settings({"b": 2})
    au._write_settings({"a": None})
    assert json.loads(settings_path.read_text()) == {"b": 2}


def test_apply_pending_update_swap_calls_reaper(monkeypatch, tmp_path):
    old = tmp_path / "system-sl-1.0.0-x86_64.AppImage"
    old.write_text("old")
    staged = old.with_name(old.name + ".new")
    staged.write_text("new")
    monkeypatch.setenv("APPIMAGE", str(old))
    monkeypatch.setattr(au, "_settings_path", lambda: tmp_path / "settings.json")
    au._write_settings({
        "pending_appimage_update": str(staged),
        "pending_appimage_name": "system-sl-2.0.0-x86_64.AppImage",
    })
    relaunched = []
    reaped = []
    monkeypatch.setattr(au, "_relaunch", lambda target: relaunched.append(Path(target)))
    import system_sl.utils.appimage_install as appimage_install
    monkeypatch.setattr(appimage_install, "appimage_moved", lambda target: None)
    import system_sl.utils.process_cleanup as process_cleanup
    monkeypatch.setattr(process_cleanup, "reap_before_update_relaunch", lambda: reaped.append(True))

    au.apply_pending_update()

    target = tmp_path / "system-sl-2.0.0-x86_64.AppImage"
    assert target.read_text() == "new"
    assert not old.exists()
    assert au.os.environ.get("APPIMAGE") == str(target)
    assert relaunched == [target]
    assert reaped
    new_settings = json.loads((tmp_path / "settings.json").read_text())
    assert "pending_appimage_update" not in new_settings


def test_install_update_replaces_binary_and_reaps(monkeypatch, tmp_path):
    target = tmp_path / "bin" / "system-sl"
    new_binary = tmp_path / "new-binary"
    new_binary.write_text("new")
    monkeypatch.setattr(au, "binary_install_path", lambda: target)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    reaped = []
    import system_sl.utils.process_cleanup as process_cleanup
    monkeypatch.setattr(
        process_cleanup,
        "reap_app_processes",
        lambda **kwargs: reaped.append(kwargs) or set(),
    )

    au.install_update(new_binary)

    assert target.read_text() == "new"
    assert reaped and reaped[0]["include_all_other"] is True
    assert (tmp_path / "home" / ".local" / "share" / "applications" / "system-sl.desktop").is_file()
