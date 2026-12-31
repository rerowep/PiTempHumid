import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone

import h5py
import numpy as np
import pytest
from PySide6.QtCore import QBuffer, QPoint, QPointF, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest

from pi_temp_humid import gui, radar
from pi_temp_humid.radar import (
    MapTile,
    Radar,
    RadarFrame,
    RadarSource,
    darken_map,
    fetch_map,
    map_position,
    region_origin,
    to_swiss_grid,
)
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


def _h5(rate=0.0) -> bytes:
    rates = np.full((640, 710), rate)
    rates[0, 0] = np.nan  # no radar coverage
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as file:
        file["dataset1/data1/data"] = rates
    return buffer.getvalue()


def _name(when: datetime) -> str:
    return f"rzc{when:%y%j%H%M}vl.001.h5"


class FakeWeb:
    def __init__(self, monkeypatch, *ages):
        now = datetime.now(timezone.utc)
        self.times = [now - timedelta(minutes=age) for age in ages]
        self.urls, self.fail = [], ""
        monkeypatch.setattr(radar, "_download", self.download)

    def download(self, url, timeout):
        self.urls.append(url)
        if self.fail and self.fail in url:
            raise OSError("offline")
        if "/items/" in url:
            names = [_name(when) for when in self.times if url.endswith(f"{when:%Y%m%d}-ch")]
            names.append("cpc" + _name(datetime.now(timezone.utc))[3:])
            return json.dumps({"assets": {name: {"href": f"https://radar/{name}"} for name in names}}).encode()
        return _h5(5.0) if url.startswith("https://radar/") else b"tile"

    def count(self, text):
        return sum(text in url for url in self.urls)


def test_source_loads_only_new_images_of_the_last_two_hours(monkeypatch):
    web = FakeWeb(monkeypatch, 5, 10, 180)
    source = RadarSource(46.10276, 7.07245)
    first = source.fetch()
    assert len(first.frames) == 2
    assert first.frames[0].time < first.frames[1].time <= datetime.now()

    web.times.append(datetime.now(timezone.utc))
    assert len(source.fetch().frames) == 3
    assert web.count("https://radar/") == 3


def test_source_reads_yesterday_after_midnight(monkeypatch):
    source = RadarSource(46.1, 7.07)
    now = datetime(2027, 1, 1, 0, 30, tzinfo=timezone.utc)

    def download(url, timeout):
        if "20270101" in url:
            raise urllib.error.HTTPError(url, 404, "not found", None, None)
        names = ("rzc263652355vl.001.h5", "rzc263652000vl.001.h5")
        return json.dumps({"assets": {name: {"href": name} for name in names}}).encode()

    monkeypatch.setattr(radar, "_download", download)
    assert source._list_files(now) == {names: now - timedelta(minutes=35) for names in ("rzc263652355vl.001.h5",)}


def test_swiss_grid_matches_known_points():
    # Bern, the origin of the Swiss grid, and the corner given in the radar files
    east, north = to_swiss_grid(46.951082877, 7.438632495)
    assert (east, north) == pytest.approx((2_600_000, 1_200_000), abs=2)
    east, north = to_swiss_grid(49.3744010925293, 2.689419984817505)
    assert (east, north) == pytest.approx((radar.GRID_EAST, radar.GRID_NORTH), abs=300)


def test_rain_is_drawn_at_the_right_place(monkeypatch):
    source = RadarSource(46.10276, 7.07245)
    source._cells = source._pixel_cells()
    rates = np.zeros((640, 710))
    # Sion: one wet cell and its neighbours
    east, north = to_swiss_grid(46.2331, 7.3606)
    row, column = int((radar.GRID_NORTH - north) // 1000), int((east - radar.GRID_EAST) // 1000)
    rates[row - 1 : row + 2, column - 1 : column + 2] = 5.0
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as file:
        file["dataset1/data1/data"] = rates
    classes = np.frombuffer(source._draw(buffer.getvalue()), np.uint8).reshape(radar.REGION_HEIGHT, radar.REGION_WIDTH)
    x, y = map_position(46.2331, 7.3606)
    left, top = region_origin(46.10276, 7.07245)
    pixel_x, pixel_y = int(x - left), int(y - top)
    assert classes[pixel_y, pixel_x] == 4  # 4 to 6 mm/h
    wet_y, wet_x = np.nonzero(classes)
    assert abs(wet_y.mean() - pixel_y) < 4
    assert abs(wet_x.mean() - pixel_x) < 4


LAND, LAKE, RIVER = (230, 230, 230), (218, 240, 254), (70, 160, 205)


def test_darken_map_fills_lakes_and_removes_lettering():
    pixels = np.full((60, 80, 3), LAND, np.uint8)
    pixels[10:50, 10:50] = LAKE
    pixels[28:30, 25:35] = RIVER  # blue lettering on the lake
    pixels[28:32, 60:70] = 10  # black lettering on land
    dark = darken_map(pixels)
    assert (dark[15:45, 15:45] == radar.WATER_COLOR).all()
    assert tuple(dark[30, 65]) == radar.LAND_COLOR
    assert dark[5, 70].max() < 100
    assert dark[5, 70].min() == dark[5, 70].max()


def test_darken_map_keeps_rivers_thin():
    pixels = np.full((60, 60, 3), LAND, np.uint8)
    pixels[:, 30] = pixels[30, :] = RIVER  # two rivers that meet
    dark = darken_map(pixels).astype(int)
    blue = dark[..., 2] - dark[..., 0] > 20
    assert blue[:, 30].all()
    assert blue.sum() == 60 + 60 - 1


@pytest.mark.parametrize("scale", radar.MAP_SCALES)
def test_map_tiles_cover_the_region(monkeypatch, scale):
    web = FakeWeb(monkeypatch)
    tiles = fetch_map(46.10276, 7.07245, scale)
    assert web.count(f"/3857/{radar.MAP_ZOOM + scale - 1}/") == len(tiles)
    assert min(t.x for t in tiles) <= 0
    assert min(t.y for t in tiles) <= 0
    assert max(t.x for t in tiles) + radar.TILE_SIZE >= radar.REGION_WIDTH * scale
    assert max(t.y for t in tiles) + radar.TILE_SIZE >= radar.REGION_HEIGHT * scale


def test_source_reports_errors(monkeypatch):
    web = FakeWeb(monkeypatch)
    with pytest.raises(ValueError, match="no recent"):
        RadarSource(46.1, 7.07).fetch()
    web.times, web.fail = [datetime.now(timezone.utc)], "https://radar/"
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
    win = gui.MainWindow(
        db_path=db_path,
        reader=_NoReader(),
        weather_fetcher=_CountingFetcher(),
        radar_fetcher=fetcher,
        map_fetcher=_CountingFetcher(),
    )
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
    classes = bytes([3]) * (radar.REGION_WIDTH * radar.REGION_HEIGHT)
    frames = tuple(RadarFrame(now - timedelta(minutes=10 * i), classes) for i in (2, 1, 0))
    return Radar(now, frames)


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
    win._last_press = None
    win.on_user_activity(QPointF(win.radar_view.mapToGlobal(QPoint(20, 20))))  # header, beside the tabs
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


def test_radar_retries_soon_after_an_error(radar_window):
    win, fetcher = radar_window
    win.show_radar()
    win._on_radar_error("connection reset")
    assert 0 < win._radar_timer.remainingTime() < gui.RADAR_CHECK_MS / 2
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
    picture = QImage(radar.REGION_WIDTH, radar.REGION_HEIGHT, QImage.Format_RGB888)
    picture.fill(Qt.black)
    win._on_map((1, picture))
    for _ in range(2):
        win.radar_view.zoom_by(1)
        assert not win.grab().isNull()
    pixel = win.radar_view.grab().toImage().pixelColor(400, 330)
    assert pixel.blue() > 120 > 60 > pixel.red()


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


# -- Zoom and drag ------------------------------------------------------------


def _drag(win, start: QPoint, *stops: QPoint):
    """Press, move and release on the radar like a finger does, through the event filter."""
    win._last_press = None
    QTest.mousePress(win.radar_view, Qt.LeftButton, pos=start)
    for stop in stops:
        QTest.mouseMove(win.radar_view, stop)
    QTest.mouseRelease(win.radar_view, Qt.LeftButton, pos=stops[-1] if stops else start)


def test_initial_view_looks_south_west_and_shows_lake_geneva(radar_window):
    win, _fetcher = radar_window
    win.show_radar()
    view, area = win.radar_view, win.radar_view._map_rect()
    home = view._to_screen(view._home)
    assert home.x() - area.left() > 1.5 * (area.right() - home.x())
    assert area.bottom() - home.y() > home.y() - area.top()
    towns = {name: view._to_screen(pos) for name, _zoom, pos in view._towns}
    assert all(area.contains(towns[name]) for name in ("Genève", "Lausanne", "Montreux", "Lyon"))


def test_tap_on_map_returns_to_clock_but_drag_moves_it(radar_window):
    win, _fetcher = radar_window
    win.show_radar()
    view = win.radar_view
    before = view._corner
    _drag(win, QPoint(300, 200), QPoint(320, 220), QPoint(350, 230))
    assert win.is_radar_shown()
    assert view._corner == before - QPointF(50, 30)
    assert not view.is_initial_view()
    _drag(win, QPoint(300, 200))
    assert win.is_clock_shown()
    # opening it again starts with the initial view
    win.show_radar()
    assert view.is_initial_view()


def test_press_that_opened_the_radar_does_not_close_it(qapp, radar_window):
    win, _fetcher = radar_window
    win.show_clock()
    win.show_radar()  # on TouchBegin; the synthesized click then lands on the map
    pos = QPoint(300, 200)
    win._last_press = (gui._now_ms(), QPointF(win.radar_view.mapToGlobal(pos)))
    QTest.mouseClick(win.radar_view, Qt.LeftButton, pos=pos)
    assert win.is_radar_shown()


def test_drag_stays_inside_the_region(radar_window):
    win, _fetcher = radar_window
    win.show_radar()
    view, area = win.radar_view, win.radar_view._map_rect()
    view._move_to(QPointF(-5000, -5000))
    assert view._corner == QPointF(0, 0)
    view._move_to(QPointF(5000, 5000))
    assert view._corner.x() + area.width() == radar.REGION_WIDTH
    assert view._corner.y() + area.height() == radar.REGION_HEIGHT


def test_zoom_buttons_keep_the_place_and_reset(radar_window):
    win, _fetcher = radar_window
    win.show_radar()
    view = win.radar_view
    home = view._to_screen(view._home)
    assert set(view._buttons()) == {"in"}
    for zoom in (2, 4):
        _drag(win, view._buttons()["in"].center().toPoint())
        assert view._zoom == zoom
        assert (view._to_screen(view._home) - home).manhattanLength() <= 4
    assert set(view._buttons()) == {"out", "home"}
    _drag(win, view._buttons()["out"].center().toPoint())
    assert view._zoom == 2
    _drag(win, view._buttons()["home"].center().toPoint())
    assert view.is_initial_view()
    assert win.is_radar_shown()


def test_maps_load_one_after_the_other(radar_window):
    win, _fetcher = radar_window
    maps = win._map_fetcher
    win.show_radar()
    assert (maps.calls, maps.scale) == (1, 1)
    win._on_map((1, QImage(4, 4, QImage.Format_RGB888)))
    assert (maps.calls, maps.scale) == (2, 2)
    win._on_map((2, QImage(4, 4, QImage.Format_RGB888)))
    win._refresh_radar()
    assert maps.calls == 2


def test_map_fetcher_joins_and_darkens_tiles(qapp, monkeypatch):
    monkeypatch.setattr(gui, "fetch_map", lambda *args: (MapTile(0, 0, _png(Qt.white)),))
    scale, picture = gui.MapFetcher(46.1, 7.07)._fetch()
    assert (scale, picture.width(), picture.height()) == (1, radar.REGION_WIDTH, radar.REGION_HEIGHT)
    assert 60 < picture.pixelColor(100, 100).red() < 120


def test_map_is_downloaded_only_once(qapp, monkeypatch):
    calls = []
    monkeypatch.setattr(gui, "fetch_map", lambda *args: calls.append(args) or (MapTile(0, 0, _png(Qt.white)),))
    fetcher = gui.MapFetcher(46.1, 7.07)
    _scale, first = fetcher._fetch()
    _scale, again = gui.MapFetcher(46.1, 7.07)._fetch()
    assert len(calls) == 1
    assert again.convertToFormat(first.format()) == first

    # a damaged file is replaced
    fetcher._cache_file().write_bytes(b"broken")
    assert fetcher._fetch()[1].size() == first.size()
    assert len(calls) == 2
