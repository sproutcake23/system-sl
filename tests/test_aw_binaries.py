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


def test_stale_binaries_ignores_mismatch_without_a_replacement_source(
    bundle, monkeypatch
):
    """A stale installed copy with no bundled replacement is not actionable."""
    aw_binaries.ensure_binaries()
    installed = aw_binaries.installed_bin_dir() / "aw-server-rust"
    _write_binary(installed, "#!/bin/sh\necho aw-server-rust old\n")
    monkeypatch.setattr(aw_binaries, "_bundle_roots", lambda: [])
    monkeypatch.setattr(aw_binaries, "_repo_bin_dir", lambda: None)

    assert aw_binaries.stale_binaries() == []


def test_installed_stamp_changes_when_a_binary_is_replaced(bundle):
    aw_binaries.ensure_binaries()
    first = aw_binaries.installed_stamp()
    installed = aw_binaries.installed_bin_dir() / "aw-server-rust"
    _write_binary(installed, "#!/bin/sh\necho aw-server-rust 10.0\n")
    assert aw_binaries.installed_stamp() != first


@pytest.fixture
def windows_bundle(tmp_path, monkeypatch):
    data = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(data))
    monkeypatch.setattr(aw_binaries.sys, "platform", "win32")
    monkeypatch.setattr(aw_binaries, "arch_key", lambda: "x86_64")
    root = tmp_path / "bundle"
    components = {
        "aw-server-rust.exe": "aw-server-rust",
        "aw-watcher-window.exe": "aw-watcher-window",
        "aw-watcher-afk.exe": "aw-watcher-afk",
    }
    entries = {}
    for name, component in components.items():
        directory = root / "windows" / "x86_64" / component
        exe_hash = _write_binary(directory / name, f"MZ-{name}")
        files = {name: exe_hash}
        if component != "aw-server-rust":
            runtime = directory / "runtime.dll"
            runtime.write_bytes(f"runtime-{component}".encode())
            files["runtime.dll"] = hashlib.sha256(runtime.read_bytes()).hexdigest()
        entries[name] = {
            "sha256": exe_hash,
            "version": f"{name} 0.14.6",
            "size": (directory / name).stat().st_size,
            "files": files,
        }
    manifest = {
        "schema": aw_binaries.MANIFEST_SCHEMA,
        "windows": {
            "aw_version": "0.14.6",
            "binaries": {"x86_64": entries},
            "release": {
                "tag": "aw-v1.0.0",
                "assets": {
                    "x86_64": {
                        "url": "https://example.invalid/aw-windows-x86_64.zip",
                        "sha256": "1" * 64,
                        "size": 1,
                    }
                },
            },
        },
    }
    (root / aw_binaries.MANIFEST_NAME).write_text(json.dumps(manifest))
    monkeypatch.setattr(aw_binaries, "_bundle_roots", lambda: [root])
    monkeypatch.setattr(aw_binaries, "_repo_bin_dir", lambda: None)
    return {"root": root, "manifest": manifest, "data": data}


def test_windows_paths_use_localappdata_and_component_dirs(windows_bundle):
    data = windows_bundle["data"]
    assert aw_binaries.data_dir() == data / "system-sl" / "activitywatch"
    assert aw_binaries.database_path() == (
        data / "system-sl" / "activitywatch" / "sqlite.db"
    )
    assert aw_binaries.window_watcher_binary_name() == "aw-watcher-window.exe"
    assert aw_binaries.afk_watcher_binary_name() == "aw-watcher-afk.exe"
    assert aw_binaries.binary_path("aw-watcher-window.exe") == (
        data
        / "system-sl"
        / "activitywatch"
        / "bin"
        / "aw-watcher-window"
        / "aw-watcher-window.exe"
    )


def test_platform_manifest_and_version_prefer_windows_block(tmp_path, monkeypatch):
    manifest = {
        "aw_version": "linux-version",
        "windows": {"aw_version": "0.14.6"},
    }
    monkeypatch.setattr(aw_binaries.sys, "platform", "linux")
    assert aw_binaries.platform_manifest(manifest) == manifest
    assert aw_binaries.manifest_version(manifest) == "linux-version"
    monkeypatch.setattr(aw_binaries.sys, "platform", "win32")
    assert aw_binaries.platform_manifest(manifest) == manifest["windows"]
    assert aw_binaries.manifest_version(manifest) == "0.14.6"


def test_windows_ensure_binaries_installs_component_trees(windows_bundle):
    ready = aw_binaries.ensure_binaries()
    assert set(ready) == set(aw_binaries.WINDOWS_BINARY_NAMES)
    window = ready["aw-watcher-window.exe"]
    afk = ready["aw-watcher-afk.exe"]
    server = ready["aw-server-rust.exe"]
    assert window.parent.name == "aw-watcher-window"
    assert (window.parent / "runtime.dll").is_file()
    assert (afk.parent / "runtime.dll").is_file()
    assert not (server.parent / "runtime.dll").exists()
    assert window.is_file() and afk.is_file() and server.is_file()
    assert aw_binaries.stale_binaries() == []


def test_windows_runtime_tamper_marks_component_stale_and_is_repaired(windows_bundle):
    ready = aw_binaries.ensure_binaries()
    runtime = ready["aw-watcher-window.exe"].parent / "runtime.dll"
    runtime.write_text("corrupted")
    assert "aw-watcher-window.exe" in aw_binaries.stale_binaries()

    repaired = aw_binaries.ensure_binaries()
    assert runtime.read_text() == "runtime-aw-watcher-window"
    assert "aw-watcher-window.exe" in repaired


def test_windows_bad_bundled_replacement_keeps_working_install(windows_bundle):
    ready = aw_binaries.ensure_binaries()
    installed = ready["aw-watcher-afk.exe"]
    original = installed.read_bytes()

    bundled = (
        windows_bundle["root"]
        / "windows"
        / "x86_64"
        / "aw-watcher-afk"
        / "aw-watcher-afk.exe"
    )
    bundled.write_bytes(b"MZ-tampered")

    again = aw_binaries.ensure_binaries(force=True)
    assert again["aw-watcher-afk.exe"] == installed
    assert installed.read_bytes() == original


def test_windows_bad_runtime_replacement_keeps_working_install(windows_bundle):
    ready = aw_binaries.ensure_binaries()
    installed = ready["aw-watcher-window.exe"]
    installed_runtime = installed.parent / "runtime.dll"
    original = installed_runtime.read_bytes()

    source_runtime = (
        windows_bundle["root"]
        / "windows"
        / "x86_64"
        / "aw-watcher-window"
        / "runtime.dll"
    )
    source_runtime.write_text("bad replacement")

    again = aw_binaries.ensure_binaries(force=True)
    assert again["aw-watcher-window.exe"] == installed
    assert installed_runtime.read_bytes() == original


def test_windows_rejects_non_x86_64(windows_bundle, monkeypatch):
    monkeypatch.setattr(aw_binaries, "arch_key", lambda: "aarch64")
    assert aw_binaries.ensure_binaries() == {}


def test_safe_relative_parts_rejects_escapes():
    assert aw_binaries.safe_relative_parts("runtime/file.dll") == (
        "runtime",
        "file.dll",
    )
    assert aw_binaries.safe_relative_parts("runtime\\file.dll") == (
        "runtime",
        "file.dll",
    )
    for unsafe in (
        "../evil",
        "/abs",
        "\\abs",
        "C:/evil",
        "sub/C:evil",
        "a/../../b",
        "a/\x00b",
        "",
        None,
    ):
        assert aw_binaries.safe_relative_parts(unsafe) is None
