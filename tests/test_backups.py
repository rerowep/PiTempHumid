"""Tests for the age of the backups and its bar on the clock."""

from datetime import datetime, timedelta

import pytest

from pi_temp_humid import gui
from pi_temp_humid.backups import find_overdue

NOW = datetime(2027, 1, 20, 12, 0).astimezone()


def _write(directory, **ages):
    for name, days in ages.items():
        (directory / name).write_text((NOW - timedelta(days=days)).isoformat(timespec="seconds") + "\n")


def test_only_old_backups_are_overdue(tmp_path):
    _write(tmp_path, fresh=7.9, late=8.1, lost=30)
    assert find_overdue(str(tmp_path), NOW) == [("lost", 30), ("late", 8)]


def test_what_cannot_be_read_is_an_error(tmp_path):
    with pytest.raises(OSError, match="nowhere"):
        find_overdue(str(tmp_path / "nowhere"), NOW)
    (tmp_path / "empty").write_text("")
    with pytest.raises(ValueError, match="isoformat"):
        find_overdue(str(tmp_path), NOW)


def test_clock_names_old_backups_until_there_is_a_new_one(qapp, db_path, tmp_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    monkeypatch.setenv("PI_TEMP_SIMULATE", "1")
    monkeypatch.setenv("PI_TEMP_BACKUPS", str(tmp_path / "dates"))
    (tmp_path / "dates").mkdir()
    old = datetime.now().astimezone() - timedelta(days=9, hours=1)
    (tmp_path / "dates" / "element14").write_text(old.isoformat())
    win = gui.MainWindow(db_path=db_path)
    try:
        win.resize(784, 468)
        win.show()
        win.show_clock()
        qapp.processEvents()
        bar = win.clock_widget.backup_bar
        assert bar.isVisible() and bar.text == "Sauvegarde en retard : element14 (9 jours)"
        assert bar.geometry().top() > win.clock_widget.date_tile.geometry().bottom()
        assert bar.geometry().bottom() < win.clock_widget.music_button.geometry().top()
        bar.grab()
        (tmp_path / "dates" / "element14").write_text(datetime.now().astimezone().isoformat())
        win._check_backups()
        assert not bar.isVisible()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
