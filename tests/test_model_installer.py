"""On-demand Hugging Face GGUF installer: pinning, verification, adoption."""

import hashlib

import pytest

from system_sl.services import model_installer, research_installer


def _manifest(asset=None):
    good = {
        "display_name": "Test GGUF",
        "repo_id": "Example/Test-GGUF",
        "revision": "deadbeef",
        "filename": "model.gguf",
        "sha256": "a" * 64,
        "size": 12,
        "license": "Test License",
        "download_url": "https://huggingface.co/Example/Test-GGUF/resolve/deadbeef/model.gguf",
    }
    if asset:
        good.update(asset)
    return {"schema": 1, "default_model": "test", "models": {"test": good}}


def test_asset_for_pins_checksum_and_https():
    asset = model_installer.asset_for(manifest=_manifest())
    assert asset["sha256"] == "a" * 64
    with pytest.raises(model_installer.ModelInstallError, match="checksum"):
        model_installer.asset_for(manifest=_manifest({"sha256": "0" * 64}))
    with pytest.raises(model_installer.ModelInstallError, match="https"):
        model_installer.asset_for(manifest=_manifest({"download_url": "http://example.invalid/m"}))
    with pytest.raises(model_installer.ModelInstallError, match="Unknown"):
        model_installer.asset_for("missing", manifest=_manifest())


def test_default_manifest_is_valid():
    asset = model_installer.asset_for()
    assert asset["filename"] == "LFM3-1.7B-Q8_0.gguf"
    assert asset["size"] == 1846238496
    assert len(asset["sha256"]) == 64


def test_ensure_installed_adopts_verified_local_copy(tmp_path, monkeypatch):
    manifest = _manifest()
    data = b"verified-gguf-bytes"
    digest = hashlib.sha256(data).hexdigest()
    manifest["models"]["test"]["sha256"] = digest
    manifest["models"]["test"]["size"] = len(data)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(model_installer, "load_manifest", lambda _m=None: manifest)

    owned = tmp_path / "owned.gguf"
    owned.write_bytes(data)
    monkeypatch.setattr(model_installer, "_local_candidates", lambda _a: [owned])

    called = []

    def no_download(*args, **kwargs):
        called.append(True)

    monkeypatch.setattr(research_installer, "download", no_download)
    path = model_installer.ensure_installed()
    assert path.read_bytes() == data
    assert not called
    assert model_installer.installed_model_path().is_file()


def test_ensure_installed_downloads_and_refuses_bad_checksum(tmp_path, monkeypatch):
    manifest = _manifest()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(model_installer, "load_manifest", lambda _m=None: manifest)
    monkeypatch.setattr(model_installer, "_local_candidates", lambda _a: [])

    def fake_download(url, dest, **kwargs):
        dest.write_bytes(b"wrong bytes")
        return dest

    monkeypatch.setattr(research_installer, "download", fake_download)
    with pytest.raises(model_installer.ModelInstallError, match="SHA-256"):
        model_installer.ensure_installed()
    assert not model_installer.installed_model_path()
    assert not list(model_installer.install_dir(model_installer.asset_for()).glob("*.part"))

    good = b"good bytes"
    digest = hashlib.sha256(good).hexdigest()
    manifest["models"]["test"]["sha256"] = digest
    manifest["models"]["test"]["size"] = len(good)

    def good_download(url, dest, **kwargs):
        dest.write_bytes(good)
        return dest

    monkeypatch.setattr(research_installer, "download", good_download)
    path = model_installer.ensure_installed()
    assert path.read_bytes() == good
    assert model_installer.model_status()["installed"] is True
    assert model_installer.remove_installed() is True
    assert model_installer.model_status()["installed"] is False
