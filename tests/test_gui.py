from datetime import datetime, timedelta, timezone

import pytest
from PySide6.QtCore import QDateTime, QTimer

from pi_temp_humid import gui
from pi_temp_humid.storage import get_recent_readings, save_reading


class FakeReader(gui.SensorReader):
    """Deliver queued readings synchronously instead of reading hardware."""

    def __init__(self):
        super().__init__(sensor="fake", pin=0)
        self.queue = []

    def start(self):
        if self.queue:
            self.finished.emit(*self.queue.pop(0))


@pytest.fixture
def window(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_PRUNE_ENABLED", "0")
    monkeypatch.setenv("PI_TEMP_START_CLOCK", "0")
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    win = gui.MainWindow(db_path=db_path, reader=FakeReader())
    win.resize(800, 480)
    win.show()
    qapp.processEvents()
    yield win
    win.shutdown()
    win.close()
    win.deleteLater()


def _view_end(win):
    return int(win.x_axis.max())


def test_reading_is_charted_and_saved(window, db_path):
    window._reader.queue.append((21.5, 45.0))
    window.read_once()

    assert window.temp_series.count() == 1
    assert window.temp_tile.value == 21.5
    assert window.hum_tile.value == 45.0
    assert get_recent_readings(db_path)[-1][1:4] == (21.5, 45.0, "fake")


def test_history_label_shows_local_time(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_PRUNE_ENABLED", "0")
    save_reading(db_path, 19.0, 55.0, None, None)
    win = gui.MainWindow(db_path=db_path, reader=FakeReader())
    try:
        assert win.temp_series.count() == 1
        assert f"Mesure : {datetime.now():%H:%M}" in win.status_label.text()
    finally:
        win.shutdown()
        win.deleteLater()


def test_shrinking_window_keeps_history(window):
    old = int((datetime.now(timezone.utc) - timedelta(days=2)).timestamp() * 1000)
    window._append_points([(old, 20.0, 50.0)])
    window.range_buttons.button(gui.RANGES["Jour"]).click()
    window._reader.queue.append((21.0, 51.0))
    window.read_once()
    window.range_buttons.button(gui.RANGES["Semaine"]).click()

    assert window.temp_series.count() == 2


def test_history_capped(window, monkeypatch):
    monkeypatch.setattr(gui, "MAX_HISTORY", 5)
    now = QDateTime.currentMSecsSinceEpoch()
    window._append_points([(now - i * 1000, float(i), 50.0) for i in range(8, 0, -1)])
    assert len(window._times) == 5

    window._reader.queue.append((99.0, 51.0))
    window.read_once()
    assert len(window._times) == 5
    assert window._temp_points[-1].y() == 99.0


def test_chart_gets_only_visible_points_thinned(window):
    now = QDateTime.currentMSecsSinceEpoch()
    minute = 60 * 1000
    # 30 days at one reading per minute; the default view shows one week
    window._append_points([(now - i * minute, 20.0, 50.0) for i in range(30 * 24 * 60, -1, -1)])

    count = window.temp_series.count()
    assert 0 < count <= window.chart_view.width() + 3
    start, _end = window._view_range_ms()
    assert window.temp_series.at(1).x() >= start
    assert window.temp_series.at(count - 1).x() == window._times[-1]


def test_pan_into_past_stops_following(window):
    window.pan_by_pixels(-200)
    panned_end = _view_end(window)
    assert panned_end < QDateTime.currentMSecsSinceEpoch() - 60_000

    window._reader.queue.append((21.0, 51.0))
    window.read_once()
    assert _view_end(window) == panned_end

    window.reset_view()
    assert _view_end(window) >= QDateTime.currentMSecsSinceEpoch() - 1000


def test_small_pan_and_edge_zoom_keep_following(window):
    window.pan_by_pixels(-1)
    assert window._follow_live
    window.zoom_at(1.2, window.chart.plotArea().right())
    assert window._follow_live


def test_unexpected_read_error_does_not_stop_polling(monkeypatch):
    def broken():
        raise KeyError("boom")

    monkeypatch.setattr(gui, "read_simulated", broken)
    reader = gui.SensorReader(sensor="fake", pin=0, simulate=True)
    errors = []
    reader.failed.connect(errors.append)
    reader._busy = True
    reader._run()
    assert not reader._busy
    assert errors == ["'boom'"]


def test_view_never_extends_into_future(window):
    window.pan_by_pixels(10_000)
    assert _view_end(window) <= QDateTime.currentMSecsSinceEpoch()
    window.zoom_at(1 / 1.2, 400)
    assert _view_end(window) <= QDateTime.currentMSecsSinceEpoch()


def test_zoom_keeps_anchor_and_respects_minimum(window):
    start, end = window._view_range_ms()
    area = window.chart.plotArea()
    window.zoom_at(2.0, area.left())
    new_start, new_end = window._view_range_ms()
    assert new_start == pytest.approx(start, abs=1000)
    assert new_end - new_start == pytest.approx((end - start) / 2, rel=0.01)

    for _ in range(100):
        window.zoom_at(2.0, area.center().x())
    new_start, new_end = window._view_range_ms()
    assert new_end - new_start >= gui.MIN_SPAN_MS


def test_starts_on_clock_by_default(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_PRUNE_ENABLED", "0")
    monkeypatch.delenv("PI_TEMP_START_CLOCK", raising=False)
    win = gui.MainWindow(db_path=db_path, reader=FakeReader())
    try:
        assert win.is_clock_shown()
        win.on_user_activity()
        assert not win.is_clock_shown()
    finally:
        win.shutdown()
        win.deleteLater()


def test_activity_leaves_clock(window):
    window.show_clock()
    assert window.is_clock_shown()
    assert not window.clear_button.isVisible()

    window.on_user_activity()
    assert not window.is_clock_shown()
    assert window.clear_button.isVisible()


def test_clock_cards_show_time(window):
    # the minute may tick over during show_clock(), so accept either side of it
    before = QDateTime.currentDateTime()
    window.show_clock()
    after = QDateTime.currentDateTime()
    face = window.clock_widget
    shown = face.hours_card.text + face.minutes_card.text
    assert shown in {before.toString("HHmm"), after.toString("HHmm")}


def test_clock_wakes_at_next_minute(window):
    # read first: a new second may begin while the clock is shown
    second = QDateTime.currentDateTime().time().second()
    window.show_clock()
    assert window._clock_tick.isActive()
    assert window._clock_tick.remainingTime() <= (60 - second) * 1000 + 20
    window.show_climate()
    assert not window._clock_tick.isActive()


def test_new_reading_updates_clock(window):
    window.show_clock()
    window._reader.queue.append((23.4, 55.0))
    window.read_once()
    assert window.clock_widget.temp_tile.text == "23.4°"
    assert window.clock_widget.hum_tile.text == "55 %"


def test_flip_card_keeps_only_current_faces(window):
    window.show_clock()
    card = window.clock_widget.minutes_card
    for minute in range(10):
        card.set_text(f"{minute:02d}")
        card.grab()
    assert set(card._faces) <= {"08", "09"}


def test_clock_info_aligned_and_date_fits(window, qapp):
    window.show_clock()
    qapp.processEvents()  # the chart's controls give their room to the clock
    face = window.clock_widget
    date, temp, hum = (tile.geometry() for tile in (face.date_tile, face.temp_tile, face.hum_tile))
    hours, minutes = face.hours_card.geometry(), face.minutes_card.geometry()
    assert (date.left(), date.width()) == (hours.left(), hours.width())
    assert temp.left() == minutes.left() and hum.right() == pytest.approx(minutes.right(), abs=1)
    # the full width of the screen is used
    assert hours.left() == face.MARGIN and minutes.right() == pytest.approx(face.width() - face.MARGIN, abs=2)
    assert temp.right() < hum.left() and temp.top() == hum.top() == date.top()

    face.set_info("Mercredi 30 septembre " * 3, -12.3, 100.0)
    shrunk, width, _icon = face.date_tile._fit()
    assert width <= face.date_tile.width()
    face.grab()
    face.set_info("Jeudi 1 octobre", None, None)
    assert face.date_tile._fit()[0] > shrunk
    assert face.temp_tile.text == face.hum_tile.text == "–"


def test_flip_card_animates_and_finishes(window, qapp):
    window.show_clock()
    card = window.clock_widget.minutes_card
    card.set_text("98", animate=False)
    card.set_text("99")
    assert card._anim.state() == gui.QVariantAnimation.Running
    # paint both flip phases: old top turning down, new bottom landing
    card._on_progress(0.25)
    card.grab()
    card._on_progress(0.75)
    card.grab()

    card._anim.setCurrentTime(card.FLIP_MS)
    assert card._progress == 1.0
    assert card.text == "99"


def test_interval_from_environment(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_INTERVAL", "7")
    win = gui.MainWindow(db_path=db_path, reader=FakeReader())
    try:
        assert win._read_timer.interval() == 7 * 60 * 1000
    finally:
        win.shutdown()
        win.deleteLater()


def test_range_button_returns_to_now(window):
    button = window.range_buttons.button(gui.RANGES["Mois"])
    button.click()
    start, end = window._view_range_ms()
    assert end - start == gui.RANGES["Mois"] * 1000

    window.pan_by_pixels(-200)
    assert not window._follow_live
    button.click()
    assert window._follow_live
    assert button.isChecked()


def test_both_charts_share_the_time_axis(window):
    window.pan_by_pixels(-100)
    assert (window.x_axis.min(), window.x_axis.max()) == (window.hum_x_axis.min(), window.hum_x_axis.max())
    top, bottom = window.chart.plotArea(), window.hum_view.chart().plotArea()
    assert (top.left(), top.width()) == (bottom.left(), bottom.width())


def test_tiles_show_trend_and_extremes_of_the_visible_range(window, monkeypatch):
    noon = int(datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp() * 1000)
    monkeypatch.setattr(gui, "_now_ms", lambda: noon)
    minute = 60 * 1000
    window._append_points(
        [
            (noon - 24 * 60 * minute, 10.0, 90.0),  # yesterday
            (noon - 70 * minute, 20.0, 45.0),
            (noon - 5 * minute, 22.0, 44.0),
        ]
    )
    window._reader.queue.append((22.0, 44.0))
    window.read_once()

    assert (window.temp_tile.trend, window.hum_tile.trend) == (1, 0)
    # a week is shown, so yesterday's reading counts
    assert (window.temp_tile.extremes, window.hum_tile.extremes) == ((10.0, 22.0), (44.0, 90.0))
    window.set_range(12 * 3600)
    assert (window.temp_tile.extremes, window.hum_tile.extremes) == ((20.0, 22.0), (44.0, 45.0))
    window.climate_view.grab()


@pytest.mark.parametrize(("value", "extremes"), [(23.6, (21.8, 24.0)), (-10.5, (-12.5, -10.1)), (100.0, (99.9, 100.0))])
def test_tile_parts_do_not_overlap(window, value, extremes):
    tile = window.temp_tile
    tile.set_values(value, 0)
    tile.set_extremes(extremes)
    width = tile.width() - 28
    _size, value_width, range_width = tile._fit(width)
    assert value_width + tile.ARROW_WIDTH + range_width + 2 * tile.GAP <= width


def test_thinning_keeps_short_dips():
    points = [gui.QPointF(i, 20.0) for i in range(5000)]
    points[1234].setY(12.0)
    points[4321].setY(30.0)
    thinned = gui._thin(points, 700)
    assert len(thinned) <= 702
    assert {12.0, 20.0, 30.0} == {point.y() for point in thinned}
    assert (thinned[0].x(), thinned[-1].x()) == (0, 4999)


def test_trend_unknown_without_older_readings(window):
    window._reader.queue.append((22.0, 44.0))
    window.read_once()
    assert window.temp_tile.trend is None


@pytest.mark.parametrize(("hum", "word"), [(39.9, "sec"), (40, "bon"), (60, "bon"), (60.1, "humide")])
def test_comfort(hum, word):
    assert gui._comfort(hum)[0] == word


@pytest.mark.parametrize(
    ("low", "high", "min_span", "expected"),
    [
        (21.9, 22.1, 4, (20, 24, 5)),
        (18.2, 25.6, 4, (18, 26, 5)),
        (28, 47, 10, (20, 50, 4)),
        (-3.5, 31, 4, (-10, 40, 6)),
    ],
)
def test_nice_range(low, high, min_span, expected):
    start, end, ticks = gui._nice_range(low, high, min_span)
    assert start <= low
    assert end >= high
    assert ticks <= 5
    if ticks == expected[2]:
        assert (start, end) == expected[:2]


def test_read_error_keeps_last_values(window):
    window._reader.queue.append((22.0, 44.0))
    window.read_once()
    window._on_read_error("<no answer>")
    assert window.temp_tile.value == 22.0
    assert "&lt;no answer&gt;" in window.status_label.text()


def test_controls_fit_small_display(window):
    # sizeHint, not minimumSizeHint: below it the button labels get clipped
    assert window.climate_view.sizeHint().width() <= 800 - 16
    assert window.climate_view.minimumSizeHint().height() <= 480 - 12


def test_climate_page_has_the_bar_of_the_other_pages(window, qapp):
    page = window.climate_view
    window.show_climate()
    qapp.processEvents()
    assert window.temp_tile.mapTo(page, window.temp_tile.rect().topLeft()).y() >= page.height() * page.HEADER_RATIO

    def press(pos):
        window._last_press = None
        window.on_user_activity(gui.QPointF(page.mapToGlobal(pos.toPoint())))

    press(gui.QPointF(400, 250))
    window.on_user_activity()  # mouse wheel
    assert window.is_climate_shown()
    press(page._tab_rects()["week"].center())
    assert window.is_week_shown()
    press(page._tab_rects()["climate"].center())
    assert window.is_climate_shown()
    press(gui.QPointF(page.width() - 35, 30))
    assert window.is_clock_shown()


def test_value_axis_is_labelled_at_every_line(window, qapp):
    now = QDateTime.currentMSecsSinceEpoch()
    window._append_points([(now - 7200_000, 18.3, 27.8), (now - 3600_000, 24.9, 41.4)])
    window.show_climate()
    qapp.processEvents()
    for view, axis in ((window.chart_view, window.y_temp), (window.hum_view, window.y_hum)):
        assert axis.tickCount() == 5
        area, shot = view.chart().plotArea(), view.grab().toImage()
        for index in range(5):
            y = area.bottom() - area.height() * index / 4
            # a number is higher than the three dots that Qt would draw
            rows = {
                row
                for row in range(max(0, int(y) - 8), min(shot.height(), int(y) + 8))
                for x in range(int(area.left()) - 7)
                if shot.pixelColor(x, row).value() > 120
            }
            assert len(rows) >= 8


def test_clear_data_only_after_confirmation(window, db_path, monkeypatch):
    save_reading(db_path, 20.0, 50.0, None, None)
    window._reader.queue.append((21.0, 51.0))
    window.read_once()
    monkeypatch.setattr(window, "_confirm_clear", lambda: False)
    window.clear_button.click()
    assert len(get_recent_readings(db_path)) == 2

    monkeypatch.setattr(window, "_confirm_clear", lambda: True)
    window.clear_button.click()
    assert window.temp_series.count() == 0
    assert (window.temp_tile.value, window.temp_tile.extremes) == (None, None)
    assert get_recent_readings(db_path) == []


def test_clear_dialog_defaults_to_cancel(window):
    def press_enter():
        box = window.findChild(gui.QMessageBox)
        box.defaultButton().click()

    QTimer.singleShot(0, press_enter)
    assert not window._confirm_clear()


def test_shutdown_stops_timers(window):
    window.shutdown()
    assert not any(t.isActive() for t in window.findChildren(gui.QTimer))


def _ms(when):
    return int(when.timestamp() * 1000)


def test_time_ticks_one_week_ticks_each_midnight():
    end = datetime(2026, 10, 1, 20, 42)
    ticks = gui._time_ticks(_ms(end - timedelta(weeks=1)), _ms(end), max_ticks=7)
    assert [datetime.fromtimestamp(ms / 1000) for ms, _ in ticks] == [
        datetime(2026, 9, day, 0, 0) for day in range(25, 31)
    ] + [datetime(2026, 10, 1)]
    assert ticks[-1][1] == "jeu. 1"


def test_time_ticks_hours_show_date_at_midnight():
    end = datetime(2026, 10, 1, 20, 42)
    labels = [label for _, label in gui._time_ticks(_ms(end - timedelta(days=1)), _ms(end), max_ticks=7)]
    assert labels == ["01.10.", "06:00", "12:00", "18:00"]


def test_time_ticks_long_range_ticks_on_months():
    end = datetime(2026, 10, 1, 20, 42)
    ticks = gui._time_ticks(_ms(end - timedelta(days=180)), _ms(end), max_ticks=7)
    assert all(datetime.fromtimestamp(ms / 1000).day == 1 for ms, _ in ticks)
    assert 2 <= len(ticks) <= 7
