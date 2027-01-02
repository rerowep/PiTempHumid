import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def _no_real_backlight(monkeypatch):
    # tests run on the Pi too; never dim the real display
    monkeypatch.setenv("PI_TEMP_DIM", "0")


@pytest.fixture(autouse=True)
def _no_calibration(monkeypatch):
    monkeypatch.delenv("PI_TEMP_TEMP_OFFSET", raising=False)
    monkeypatch.delenv("PI_TEMP_HUM_OFFSET", raising=False)


@pytest.fixture(autouse=True)
def _own_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


@pytest.fixture(autouse=True)
def _own_config(monkeypatch, tmp_path):
    # without the real key, tests on the Pi can never switch the real lamp
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


@pytest.fixture(autouse=True)
def _no_onair_lookups(monkeypatch):
    monkeypatch.setenv("PI_TEMP_ONAIR", "0")


@pytest.fixture(autouse=True)
def _no_calls(monkeypatch):
    monkeypatch.delenv("PI_TEMP_CALLS", raising=False)
    monkeypatch.delenv("PI_TEMP_BACKUPS", raising=False)


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    from pi_temp_humid.storage import init_db

    path = str(tmp_path / "readings.db")
    init_db(path)
    return path
