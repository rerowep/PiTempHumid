import json
from datetime import datetime, timedelta

import pytest
from PySide6.QtCore import QBuffer, QPointF, Qt
from PySide6.QtGui import QImage

from pi_temp_humid import gui, radar
from pi_temp_humid.radar import MapTile, Radar, RadarFrame, RadarSource
from pi_temp_humid.weather import RAIN_STEP, RainStep, Weather, build_url, parse_weather, rain_text

NOW = datetime(2026, 12, 24, 12, 5)


def _steps(*amounts, snow=False, start=datetime(2026, 12, 24, 12, 0)):
    return tuple(RainStep(start + i * RAIN_STEP, mm, snow) for i, mm in enumerate(amounts))


def _weather(rain):
    return Weather(fetched=datetime.now(), temperature=1.0, code=3, is_day=True, days=(), rain=rain)


# -- Rain forecast ------------------------------------------------------------


def test_rain_uses_best_match_and_start_of_step():
    payload = {
        "daily": {"time": ["2026-12-24"]},
        "minutely_15": {
            "time": ["2026-12-24T12:15", "2026-12-24T12:30", "2026-12-24T12:45"],
            "precipitation_meteoswiss_icon_ch2": [9, 9, 9],
            "precipitation_best_match": [0.0, 0.4, None],
            "snowfall_best_match": [0.0, 0.3, None],
        },
    }
    rain = parse_weather(payload, NOW).rain
    assert rain == (
        RainStep(datetime(2026, 12, 24, 12, 0), 0.0, False),
        RainStep(datetime(2026, 12, 24, 12, 15), 0.4, True),
    )
    assert "minutely_15=precipitation,snowfall" in build_url(46.1, 7.07)


@pytest.mark.parametrize(
    ("steps", "text"),
    [
        (_steps(0, 0, 0.5, 0), "Pluie dans 25 min"),
        (_steps(0, 0, 0.5, 0, snow=True), "Neige dans 25 min"),
        (_steps(0, 0, 0, 0, 0, 0.5), "Pluie dans 1 h 10"),
        (_steps(0.5, 0.5, 0, 0.5), "Pluie encore 25 min"),
        (_steps(0.5, 0.5), "Pluie encore 2 h ou plus"),
        (_steps(0, 0.05), ""),
    ],
)
def test_rain_text(steps, text):
    assert rain_text(steps, NOW) == text


def test_rain_from_covers_two_hours_and_ignores_dry_or_far_rain():
    assert len(_weather(_steps(*[0.5] * 20)).rain_from(NOW)) == 9
    assert _weather(_steps(*[0.0] * 9, 5.0)).rain_from(NOW) == ()
    # an old forecast that ended before now
    assert _weather(_steps(1.0, start=NOW - timedelta(hours=3))).rain_from(NOW) == ()


# -- Radar source -------------------------------------------------------------


class FakeWeb:
    def __init__(self, monkeypatch, paths=("/a", "/b")):
        self.paths, self.urls, self.fail = list(paths), [], ""
        monkeypatch.setattr(radar, "_download", self.download)

    def download(self, url, timeout):
        self.urls.append(url)
        if self.fail and self.fail in url:
            raise OSError("offline")
        if url == radar.FRAMES_URL:
            past = [{"time": 1000 + ord(path[1]) * 600, "path": path} for path in self.paths]
            return json.dumps({"host": "https://radar", "radar": {"past": past}}).encode()
        return url.encode()

    def count(self, text):
        return sum(text in url for url in self.urls)


def test_source_loads_only_new_images(monkeypatch):
    web = FakeWeb(monkeypatch)
    source = RadarSource(46.10276, 7.07245)
    first = source.fetch()
    assert [frame.image[:15] for frame in first.frames] == [b"https://radar/a", b"https://radar/b"]
    tiles = web.count("swisstopo")
    assert tiles == len(first.tiles) > 0

    web.paths = ["/b", "/c"]
    second = source.fetch()
    assert [frame.image[:15] for frame in second.frames] == [b"https://radar/b", b"https://radar/c"]
    assert (web.count("radar/b"), web.count("swisstopo")) == (1, tiles)


def test_source_tiles_cover_the_display(monkeypatch):
    FakeWeb(monkeypatch)
    tiles = RadarSource(46.10276, 7.07245).fetch().tiles
    assert min(t.x for t in tiles) <= -radar.MAP_WIDTH / 2
    assert max(t.x for t in tiles) + radar.TILE_SIZE >= radar.MAP_WIDTH / 2
    assert min(t.y for t in tiles) <= -radar.MAP_HEIGHT / 2
    assert max(t.y for t in tiles) + radar.TILE_SIZE >= radar.MAP_HEIGHT / 2


def test_source_works_without_map_and_retries_it(monkeypatch):
    web = FakeWeb(monkeypatch)
    web.fail = "swisstopo"
    source = RadarSource(46.1, 7.07)
    assert (len(source.fetch().frames), source.fetch().tiles) == (2, ())
    web.fail = ""
    assert source.fetch().tiles


def test_source_reports_errors(monkeypatch):
    web = FakeWeb(monkeypatch, paths=())
    with pytest.raises(ValueError, match="no images"):
        RadarSource(46.1, 7.07).fetch()
    web.paths, web.fail = ["/a"], "radar/a"
    with pytest.raises(OSError, match="offline"):
        RadarSource(46.1, 7.07).fetch()
    monkeypatch.setattr(radar, "_download", lambda url, timeout: b"{}")
    with pytest.raises(ValueError, match="unexpected"):
        RadarSource(46.1, 7.07).fetch()


# -- GUI ----------------------------------------------------------------------


class _NoReader(gui.SensorReader):
    def __init__(self):
        super().__init__(sensor="fake", pin=0)

    def start(self):
        pass


class _CountingFetcher(gui.WeatherFetcher):
    def __init__(self):
        super().__init__(0, 0)
        self.calls = 0

    def start(self):
        self.calls += 1


@pytest.fixture
def radar_window(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_PRUNE_ENABLED", "0")
    fetcher = _CountingFetcher()
    win = gui.MainWindow(db_path=db_path, reader=_NoReader(), weather_fetcher=_CountingFetcher(), radar_fetcher=fetcher)
    win.resize(800, 480)
    win.show()
    qapp.processEvents()
    yield win, fetcher
    win.shutdown()
    win.close()
    win.deleteLater()


def _png(color) -> bytes:
    image = QImage(512, 512, QImage.Format_ARGB32)
    image.fill(color)
    buffer = QBuffer()
    image.save(buffer, "PNG")
    return bytes(buffer.data())


def _radar(age=timedelta()):
    now = datetime.now() - age
    frames = tuple(RadarFrame(now - timedelta(minutes=10 * i), _png(Qt.blue)) for i in (2, 1, 0))
    return Radar(now, frames, (MapTile(-100, -100, _png(Qt.white)),))


def _center(widget, rect=None) -> QPointF:
    center = (rect or widget.rect()).center()
    return QPointF(widget.mapToGlobal(center.toPoint() if rect else center))


def _tap_tab(win, page, name):
    win._last_press = None  # separate taps, not a touch and its synthesized click
    win.on_user_activity(_center(page, page._tab_rects()[name]))


def test_tabs_switch_between_week_and_radar(qapp, radar_window):
    win, _fetcher = radar_window
    win.show_week()
    _tap_tab(win, win.week_view, "radar")
    assert win.is_radar_shown()
    _tap_tab(win, win.radar_view, "radar")
    assert win.is_radar_shown()
    _tap_tab(win, win.radar_view, "week")
    assert win.is_week_shown()
    win.show_radar()
    win.on_user_activity(_center(win.radar_view))
    assert win.is_clock_shown()


def test_radar_loads_only_while_open_and_old(radar_window):
    win, fetcher = radar_window
    win._refresh_radar()
    assert fetcher.calls == 0
    win.show_radar()
    assert fetcher.calls == 1
    win._on_radar(_radar())
    win._refresh_radar()
    assert fetcher.calls == 1
    win._on_radar(_radar(age=timedelta(minutes=10)))
    win._refresh_radar()
    assert fetcher.calls == 2


def test_radar_animates_only_while_visible(qapp, radar_window):
    win, _fetcher = radar_window
    view = win.radar_view
    win._on_radar(_radar())
    assert not view._frame_timer.isActive()
    win.show_radar()
    assert view._frame_timer.isActive()
    assert view._index == 2
    view._next_frame()
    assert view._index == 0
    win.show_clock()
    assert not view._frame_timer.isActive()


def test_radar_paints_every_state(qapp, radar_window):
    win, _fetcher = radar_window
    win.show_radar()
    assert not win.grab().isNull()
    win._on_radar_error("offline")
    assert not win.grab().isNull()
    win._on_radar(_radar(age=timedelta(hours=2)))
    pixel = win.radar_view.grab().toImage().pixelColor(400, 330)
    assert pixel.blue() > 150 > pixel.red()


def test_rain_bar_appears_and_opens_radar(qapp, radar_window):
    win, _fetcher = radar_window
    clock = win.clock_widget
    full = clock.hours_card.height()
    start = datetime.now() - timedelta(minutes=5)
    win._on_weather(_weather(_steps(0, 0, 0.5, 1.0, start=start)))
    qapp.processEvents()
    assert clock.rain_bar.isVisible()
    assert clock.hours_card.height() < full
    assert clock.rain_bar.geometry().bottom() < clock.weather_strip.geometry().top()
    assert clock.weather_strip.geometry().bottom() < clock.height()
    assert not win.grab().isNull()
    win.on_user_activity(_center(clock.rain_bar))
    assert win.is_radar_shown()

    win.show_clock()
    win._on_weather(_weather(_steps(0, 0, start=start)))
    assert not clock.rain_bar.isVisible()
    assert clock.hours_card.height() == full
