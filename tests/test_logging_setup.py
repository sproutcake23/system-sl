"""A single rotating file log for both processes."""

import logging

from system_sl.utils import logging_setup


def test_configure_writes_to_the_config_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    logging_setup._configured = False
    logging_setup.configure_logging()
    logging.getLogger("system-sl.test").info("hello from the log")
    for handler in logging.getLogger().handlers:
        handler.flush()

    log_file = tmp_path / ".config" / "system-sl" / "system-sl.log"
    assert log_file.exists()
    assert "hello from the log" in log_file.read_text()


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
    logging_setup._configured = False
    target = tmp_path / "custom" / "aw.log"
    logging_setup.configure_logging(path=target)
    logging.getLogger("system-sl.explicit").info("explicit path works")
    for handler in logging.getLogger().handlers:
        handler.flush()

    assert target.is_file()
    assert "explicit path works" in target.read_text()
