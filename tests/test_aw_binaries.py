"""Checksum-verified installation of the bundled ActivityWatch binaries."""

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from system_sl.services import aw_binaries


def _write_binary(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(aw_binaries.sys, "platform", "linux")
    monkeypatch.setattr(aw_binaries, "arch_key", lambda: "x86_64")

    root = tmp_path / "bundle"
    hashes = {
        name: _write_binary(root / "x86_64" / name, f"#!/bin/sh\necho {name} 9.9\n")
        for name in aw_binaries.BINARY_NAMES
    }
    manifest = {
        "schema": aw_binaries.MANIFEST_SCHEMA,
        "binaries": {
            "x86_64": {
                name: {"sha256": digest, "version": f"{name} 9.9"}
                for name, digest in hashes.items()
            }
        },
    }
    (root / aw_binaries.MANIFEST_NAME).write_text(json.dumps(manifest))

    monkeypatch.setattr(aw_binaries, "_bundle_roots", lambda: [root])
    monkeypatch.setattr(aw_binaries, "_repo_bin_dir", lambda: None)
    return root


def test_find_bundled_prefers_the_architecture_directory(bundle):
    found = aw_binaries.find_bundled("aw-awatcher")
    assert found == bundle / "x86_64" / "aw-awatcher"


def test_find_bundled_rejects_unknown_names(bundle):
    with pytest.raises(ValueError):
        aw_binaries.find_bundled("aw-watcher-afk")


def test_database_path_is_under_the_user_data_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert aw_binaries.database_path() == (
        tmp_path / "data" / "system-sl" / "activitywatch" / "sqlite.db"
    )


def test_ensure_binaries_installs_and_verifies(bundle):
    ready = aw_binaries.ensure_binaries()
    assert set(ready) == set(aw_binaries.BINARY_NAMES)
    for name, path in ready.items():
        assert path.is_file()
        assert os.access(path, os.X_OK)
        assert path.read_text() == f"#!/bin/sh\necho {name} 9.9\n"
    assert (aw_binaries.installed_bin_dir() / aw_binaries.MANIFEST_NAME).is_file()


def test_ensure_binaries_repairs_a_corrupted_copy(bundle):
    ready = aw_binaries.ensure_binaries()
    victim = ready["aw-awatcher"]
    victim.write_text("garbage")
    victim.chmod(0o755)

    repaired = aw_binaries.ensure_binaries()
    assert repaired["aw-awatcher"].read_text() == "#!/bin/sh\necho aw-awatcher 9.9\n"


def test_ensure_binaries_refuses_a_checksum_mismatch(bundle):
    manifest_path = bundle / aw_binaries.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["binaries"]["x86_64"]["aw-awatcher"]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))

    ready = aw_binaries.ensure_binaries()
    assert "aw-awatcher" not in ready
    assert "aw-server-rust" in ready
    assert not (aw_binaries.installed_bin_dir() / "aw-awatcher").exists()


def test_ensure_binaries_skips_unsupported_architectures(bundle, monkeypatch):
    monkeypatch.setattr(aw_binaries, "arch_key", lambda: None)
    assert aw_binaries.ensure_binaries() == {}


def test_binary_report_includes_version_and_hash(bundle):
    aw_binaries.ensure_binaries()
    report = aw_binaries.binary_report()
    for name in aw_binaries.BINARY_NAMES:
        assert report[name]["version"].startswith(name)
        assert len(report[name]["sha256"]) == 64


def test_binary_report_marks_missing_binaries(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "empty"))
    monkeypatch.setattr(aw_binaries, "_bundle_roots", lambda: [])
    report = aw_binaries.binary_report()
    assert report["aw-server-rust"]["version"] == "missing"


def test_stale_binaries_is_empty_after_install(bundle):
    aw_binaries.ensure_binaries()
    assert aw_binaries.stale_binaries() == []


def test_stale_binaries_detects_a_rebuilt_bundle(bundle):
    """A newer release (e.g. one that embeds the web UI) must read as stale."""
    aw_binaries.ensure_binaries()

    rebuilt = bundle / "x86_64" / "aw-server-rust"
    _write_binary(rebuilt, "#!/bin/sh\necho aw-server-rust 10.0\n")

    manifest_path = bundle / aw_binaries.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["binaries"]["x86_64"]["aw-server-rust"]["sha256"] = hashlib.sha256(
        rebuilt.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    assert aw_binaries.stale_binaries() == ["aw-server-rust"]


def test_stale_binaries_without_a_manifest_is_empty(bundle):
    """With no manifest there is nothing to compare, so never claim stale."""
    (bundle / aw_binaries.MANIFEST_NAME).unlink()
    assert aw_binaries.stale_binaries() == []
