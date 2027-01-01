import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent

from pi_temp_humid import gui
from pi_temp_humid.backlight import LIGHT_CURVE, Backlight, percent_for_light, read_light


def _device(base, name, maximum=255, value=255):
    device = base / name
    device.mkdir()
    (device / "max_brightness").write_text(f"{maximum}\n")
    (device / "brightness").write_text(f"{value}\n")
    return device


def test_set_percent_writes_every_device(tmp_path):
    first = _device(tmp_path, "rpi_backlight")
    second = _device(tmp_path, "10-0045", maximum=100)
    backlight = Backlight(tmp_path)
    assert backlight.available
    backlight.set_percent(5)
    assert (first / "brightness").read_text() == "13"
    assert (second / "brightness").read_text() == "5"


def test_low_percent_never_rounds_to_off(tmp_path):
    device = _device(tmp_path, "bl", maximum=10)
    Backlight(tmp_path).set_percent(1)
    assert (device / "brightness").read_text() == "1"


def test_zero_and_clamping(tmp_path):
    device = _device(tmp_path, "bl")
    backlight = Backlight(tmp_path)
    backlight.set_percent(-5)
    assert (device / "brightness").read_text() == "0"
    backlight.set_percent(150)
    assert (device / "brightness").read_text() == "255"


def test_missing_sysfs_is_a_no_op(tmp_path):
    backlight = Backlight(tmp_path / "missing")
    assert not backlight.available
    backlight.set_percent(50)


@pytest.mark.parametrize(
    ("minute", "start", "end", "inside"),
    [
        (0, 0, 420, True),
        (419, 0, 420, True),
        (420, 0, 420, False),
        (1380, 1320, 360, True),
        (300, 1320, 360, True),
        (720, 1320, 360, False),
        (600, 600, 600, False),
    ],
)
def test_in_window(minute, start, end, inside):
    assert gui._in_window(minute, start, end) is inside


def test_env_minutes(monkeypatch):
    monkeypatch.setenv("X_TIME", "6:30")
    assert gui._env_minutes("X_TIME", "07:00") == 390
    monkeypatch.setenv("X_TIME", "25:00")
    assert gui._env_minutes("X_TIME", "07:00") == 420
    monkeypatch.setenv("X_TIME", "nonsense")
    assert gui._env_minutes("X_TIME", "07:00") == 420


# -- GUI ----------------------------------------------------------------------


class FakeBacklight(Backlight):
    def __init__(self):
        self.devices = ["fake"]
        self.percent = None
        self.history = []

    def set_percent(self, percent):
        self.percent = percent
        self.history.append(percent)


class _NoReader(gui.SensorReader):
    def __init__(self):
        super().__init__(sensor="fake", pin=0)

    def start(self):
        pass


@pytest.fixture
def make_window(qapp, monkeypatch):
    monkeypatch.setenv("PI_TEMP_DIM", "1")
    monkeypatch.setenv("PI_TEMP_DIM_LEVEL", "5")
    monkeypatch.setenv("PI_TEMP_START_CLOCK", "1")
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    windows = []

    def make(night: bool):
        monkeypatch.setattr(gui.MainWindow, "is_night", lambda self: self._test_night)
        monkeypatch.setattr(gui.MainWindow, "_test_night", night, raising=False)
        backlight = FakeBacklight()
        win = gui.MainWindow(db_path=None, reader=_NoReader(), backlight=backlight)
        win.resize(800, 480)
        win.show()
        qapp.processEvents()
        windows.append(win)
        return win, backlight

    yield make
    for win in windows:
        win.shutdown()
        win.close()
        win.deleteLater()


def _clock_point(win) -> QPointF:
    clock = win.clock_widget
    return QPointF(clock.mapToGlobal(clock.hours_card.geometry().center()))


def test_dim_at_night_and_full_by_day(make_window):
    night_win, night_light = make_window(night=True)
    assert night_light.percent == 5
    day_win, day_light = make_window(night=False)
    assert day_light.percent == 100


def test_touch_at_night_only_lights_up_until_idle(make_window):
    win, light = make_window(night=True)
    win.on_user_activity(_clock_point(win))
    win.on_user_release()
    assert light.percent == 100
    assert win.is_clock_shown()  # the first tap in the dark does not open the chart
    win._idle_timer.timeout.emit()
    assert light.percent == 5


def test_short_tap_by_day_opens_chart_on_release(make_window):
    win, light = make_window(night=False)
    win.on_user_activity(_clock_point(win))
    assert win.is_clock_shown()
    win.on_user_release()
    assert not win.is_clock_shown()
    assert light.percent == 100


def test_long_press_toggles_dimming(make_window):
    win, light = make_window(night=False)
    win.on_user_activity(_clock_point(win))
    win._long_press_timer.timeout.emit()
    win.on_user_release()
    assert light.percent == 5
    assert win.is_clock_shown()

    # a short tap lights it up for a while; the dim mode stays
    win._last_press = None
    win.on_user_activity(_clock_point(win))
    win.on_user_release()
    assert light.percent == 100
    assert win.is_clock_shown()
    win._idle_timer.timeout.emit()
    assert light.percent == 5

    # holding it again ends the dim mode
    win._last_press = None
    win.on_user_activity(_clock_point(win))
    win._long_press_timer.timeout.emit()
    win.on_user_release()
    assert light.percent == 100
    win._idle_timer.timeout.emit()
    assert light.percent == 100


def test_morning_ends_manual_dim(make_window):
    win, light = make_window(night=True)
    win._manual_dim = True
    win._apply_backlight()
    assert light.percent == 5
    win._test_night = False
    win._apply_backlight()
    assert light.percent == 100
    assert not win._manual_dim


def test_shutdown_restores_full_brightness(make_window):
    win, light = make_window(night=True)
    assert light.percent == 5
    win.shutdown()
    assert light.percent == 100


@pytest.mark.parametrize(("light", "percent"), [(-1, 6), (0, 6), (2.5, 7), (5, 8), (150, 59), (575, 79.5), (5000, 100)])
def test_brightness_follows_the_light(light, percent):
    assert percent_for_light(light, LIGHT_CURVE) == pytest.approx(percent)


def test_light_sensor(tmp_path):
    (tmp_path / "raw").write_text("113\n")
    assert read_light(str(tmp_path / "raw")) == 113
    with pytest.raises(OSError, match="light sensor"):
        read_light(str(tmp_path / "missing"))


@pytest.fixture
def plain_window(qapp, tmp_path, monkeypatch):
    """A screen with keys and no sensor, by day."""
    _device(tmp_path, "bl", maximum=100, value=100)
    for name, value in (("WEATHER", "0"), ("DIM", "1"), ("DIM_START", "0:00"), ("DIM_END", "0:00"), ("SENSOR", "none")):
        monkeypatch.setenv(f"PI_TEMP_{name}", value)
    monkeypatch.setenv("PI_TEMP_DESKTOP", "desktop --now")
    win = gui.MainWindow(db_path=str(tmp_path / "unused.db"), backlight=Backlight(tmp_path))
    win.resize(800, 450)
    win.show()
    qapp.processEvents()
    win.level = lambda: int((tmp_path / "bl" / "brightness").read_text())
    yield win
    win.shutdown()
    win.deleteLater()


def _key(qapp, win, key):
    qapp.sendEvent(win, QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))


def test_without_a_sensor_nothing_of_the_climate_is_left(plain_window, tmp_path):
    face = plain_window.clock_widget
    assert not face.temp_tile.isVisible() and not face.hum_tile.isVisible()
    assert face.date_tile.geometry().right() == pytest.approx(face.minutes_card.geometry().right(), abs=2)
    assert "climate" not in dict(plain_window.week_view.tabs)
    assert not (tmp_path / "unused.db").exists()
    plain_window.on_user_activity(QPointF(face.hours_card.mapToGlobal(face.hours_card.rect().center())))
    plain_window.on_user_release()
    assert plain_window.is_week_shown()


def test_key_switches_the_screen_off_and_a_touch_on(qapp, plain_window):
    face = plain_window.clock_widget
    _key(qapp, plain_window, Qt.Key_F)
    assert plain_window.level() == 0
    plain_window._on_light(500)
    assert plain_window.level() == 0
    plain_window.on_user_activity(QPointF(face.hours_card.mapToGlobal(face.hours_card.rect().center())))
    plain_window.on_user_release()
    assert plain_window.level() > 50 and plain_window.is_clock_shown()
    _key(qapp, plain_window, Qt.Key_F)
    plain_window._on_idle()
    assert plain_window.level() == 0
    _key(qapp, plain_window, Qt.Key_F)
    assert plain_window.level() > 50


def test_keys_choose_the_page(qapp, plain_window, monkeypatch):
    started = []
    monkeypatch.setattr(gui.QProcess, "startDetached", lambda *command: started.append(command))
    _key(qapp, plain_window, Qt.Key_F2)
    assert plain_window.is_music_shown()
    _key(qapp, plain_window, Qt.Key_F1)
    assert plain_window.is_clock_shown()
    _key(qapp, plain_window, Qt.Key_F3)
    assert started == [("desktop", ["--now"])]


def test_screen_gets_darker_with_the_room(plain_window):
    for _check in range(30):
        plain_window._on_light(5)
    assert plain_window.level() == 8
