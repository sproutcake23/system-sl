"""Windows Dynamic-theme regressions: transcoded wallpaper and wallust setup."""

import hashlib
import io
import os
import tarfile

from PIL import Image


def test_extensionless_windows_transcoded_wallpaper_is_accepted(tmp_path):
    from system_sl.utils.theme_gen import resolve_wallpaper_path

    transcoded = tmp_path / "TranscodedWallpaper"
    Image.new("RGB", (8, 8), (30, 60, 90)).save(transcoded, format="PNG")

    assert resolve_wallpaper_path(str(transcoded)) == str(transcoded)


def test_extensionless_non_image_file_is_still_rejected(tmp_path):
    from system_sl.utils.theme_gen import resolve_wallpaper_path

    other = tmp_path / "TranscodedWallpaper"
    other.write_bytes(b"not an image")

    assert resolve_wallpaper_path(str(other)) is None


def test_managed_wallust_download_is_verified_and_found(tmp_path, monkeypatch):
    from system_sl.services import research_installer, wallust_installer
    from system_sl.utils import wallust_theme

    # Build a fake release archive containing wallust.exe / wallust.
    name = wallust_installer.executable_name()
    payload = b"fake-wallust-binary"
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as tf:
        info = tarfile.TarInfo(name)
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    data = archive_bytes.getvalue()
    digest = hashlib.sha256(data).hexdigest()

    manifest = {
        "schema": 1,
        "version": "test-1",
        "assets": {
            wallust_installer.platform_key(): {
                "filename": "wallust-test.tar.gz",
                "sha256": digest,
                "size": len(data),
                "download_url": "https://example.invalid/wallust-test.tar.gz",
            }
        },
    }
    monkeypatch.setattr(wallust_installer, "data_dir", lambda: tmp_path / "data")

    def fake_download(url, dest, **kwargs):
        dest.write_bytes(data)
        return dest

    monkeypatch.setattr(research_installer, "download", fake_download)
    installed = wallust_installer.ensure_installed(manifest=manifest)
    assert os.path.isfile(installed)
    assert open(installed, "rb").read() == payload

    monkeypatch.setattr(wallust_installer, "load_manifest", lambda: manifest)
    monkeypatch.setattr(wallust_theme, "_bundled_dirs", lambda: iter(()))
    monkeypatch.setattr(wallust_theme.shutil, "which", lambda name: None)
    monkeypatch.delenv("SYSTEM_SL_WALLUST", raising=False)
    assert wallust_theme.find_wallust() == installed


def test_system_wallust_on_path_beats_managed_download(tmp_path, monkeypatch):
    from system_sl.services import wallust_installer
    from system_sl.utils import wallust_theme

    managed = tmp_path / wallust_installer.executable_name()
    managed.write_bytes(b"managed")
    monkeypatch.delenv("SYSTEM_SL_WALLUST", raising=False)
    monkeypatch.setattr(wallust_theme, "_bundled_dirs", lambda: iter(()))
    monkeypatch.setattr(wallust_theme.shutil, "which", lambda name: "/usr/bin/wallust")
    monkeypatch.setattr(
        wallust_installer, "find_installed_executable", lambda manifest=None: str(managed)
    )

    assert wallust_theme.find_wallust() == "/usr/bin/wallust"
