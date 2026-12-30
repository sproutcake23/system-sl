"""Rotating file log per process, plus opt-in verbose console logging."""

import logging

import pytest

from system_sl.utils import logging_setup


@pytest.fixture(autouse=True)
def _isolate_logging():
    root = logging.getLogger()
    app = logging.getLogger("system_sl")
    handlers = list(root.handlers)
    levels = (root.level, app.level)
    configured = logging_setup._configured
    logging_setup._configured = False
    root.handlers = []
    app.setLevel(logging.NOTSET)
    yield
    for handler in list(root.handlers):
        if handler not in handlers:
            handler.close()
    root.handlers = handlers
    root.setLevel(levels[0])
    app.setLevel(levels[1])
    logging_setup._configured = configured


def test_configure_writes_to_the_config_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(logging_setup.VERBOSE_ENV, raising=False)
    logging_setup.configure_logging()
    logging.getLogger("system-sl.test").info("hello from the log")
    for handler in logging.getLogger().handlers:
        handler.flush()

    log_file = tmp_path / ".config" / "system-sl" / "system-sl.log"
    assert log_file.exists()
    assert "hello from the log" in log_file.read_text()
    assert not any(
        getattr(h, "_system_sl_console", False)
        for h in logging.getLogger().handlers
    ), "console logging must be opt-in"


def test_each_long_lived_process_gets_its_own_file():
    assert logging_setup.log_filename_for([]) == logging_setup.LOG_FILENAME
    assert logging_setup.log_filename_for(["--bg"]) == logging_setup.BG_LOG_FILENAME
    assert (
        logging_setup.log_filename_for(["--aw-bg"])
        == logging_setup.AW_BG_LOG_FILENAME
    )
    # --aw-bg is checked first so a combined command still separates the
    # supervisor log from the notifier log.
    assert (
        logging_setup.log_filename_for(["--bg", "--aw-bg"])
        == logging_setup.AW_BG_LOG_FILENAME
    )


def test_configure_logging_accepts_an_explicit_path(tmp_path, monkeypatch):
    monkeypatch.delenv(logging_setup.VERBOSE_ENV, raising=False)
    target = tmp_path / "custom" / "aw.log"
    logging_setup.configure_logging(path=target)
    logging.getLogger("system-sl.explicit").info("explicit path works")
    for handler in logging.getLogger().handlers:
        handler.flush()

    assert target.is_file()
    assert "explicit path works" in target.read_text()


def test_verbose_flag_and_env():
    assert logging_setup.verbose_enabled(["--verbose"])
    assert not logging_setup.verbose_enabled([])
    import os

    old = os.environ.get(logging_setup.VERBOSE_ENV)
    try:
        os.environ[logging_setup.VERBOSE_ENV] = "1"
        assert logging_setup.verbose_enabled([])
        os.environ[logging_setup.VERBOSE_ENV] = "false"
        assert not logging_setup.verbose_enabled([])
    finally:
        if old is None:
            os.environ.pop(logging_setup.VERBOSE_ENV, None)
        else:
            os.environ[logging_setup.VERBOSE_ENV] = old


def test_verbose_mirrors_app_debug_to_terminal_and_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "verbose.log"
    logging_setup.configure_logging(path=target, verbose=True)

    logging.getLogger("system_sl.services.searxng").debug("REQ q=hello")
    logging.getLogger("httpx").debug("Headers: api_key=should-not-appear")
    logging.getLogger("system_sl.test").info("Bearer supersecrettoken123 api_key=abc123")
    for handler in logging.getLogger().handlers:
        handler.flush()

    captured = capsys.readouterr()
    file_text = target.read_text()
    assert "REQ q=hello" in captured.err
    assert "REQ q=hello" in file_text
    assert "<redacted>" in captured.err and "<redacted>" in file_text
    assert "supersecrettoken123" not in captured.err
    assert "supersecrettoken123" not in file_text
    assert "abc123" not in captured.err
    assert "abc123" not in file_text
    assert "should-not-appear" not in captured.err, "third-party DEBUG must stay off"
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("system_sl").level == logging.DEBUG


def test_bound_payload_truncates_and_honors_env(monkeypatch):
    monkeypatch.delenv(logging_setup.LOG_MAX_CHARS_ENV, raising=False)
    assert logging_setup.bound_payload("x" * 100, limit=10).endswith(
        "... [truncated 90 chars]"
    )
    assert logging_setup.bound_payload({"q": "a" * 50}, limit=1000).startswith('{"q":')
    assert "[truncated" not in logging_setup.bound_payload("y" * 100, limit=0)
    monkeypatch.setenv(logging_setup.LOG_MAX_CHARS_ENV, "8")
    assert logging_setup.bound_payload("z" * 50).endswith("... [truncated 42 chars]")
