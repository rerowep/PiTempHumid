from datetime import date, datetime, timedelta

import pytest
from PySide6.QtCore import QPointF

from pi_temp_humid import gui
from pi_temp_humid.weather import HourForecast, Weather, build_url, icon_kind, parse_weather

PAYLOAD = {
    "current": {"time": "2026-12-22T23:45", "temperature_2m": 4.5, "weather_code": 3, "is_day": 0},
    "daily": {
        "time": ["2026-12-22", "2026-12-23", "2026-12-24"],
        "weather_code_meteoswiss_icon_ch2": [3, 51, None],
        "weather_code_best_match": [2, 61, 71],
        "temperature_2m_max_meteoswiss_icon_ch2": [7.6, 6.6, None],
        "temperature_2m_max_best_match": [7.5, 6.3, 9.5],
        "temperature_2m_min_meteoswiss_icon_ch2": [0.2, 1.1, None],
        "temperature_2m_min_best_match": [1.8, 2.0, 1.8],
        "precipitation_sum_meteoswiss_icon_ch2": [0.0, 0.2, None],
        "precipitation_sum_best_match": [0.0, 0.0, 6.3],
        "precipitation_probability_max_meteoswiss_icon_ch2": [0, 14, None],
        "precipitation_probability_max_best_match": [5, 8, 40],
    },
}


def test_parse_prefers_meteoswiss_and_fills_from_best_match():
    weather = parse_weather(PAYLOAD, datetime(2026, 12, 22, 23, 50))
    assert (weather.temperature, weather.code, weather.is_day) == (4.5, 3, False)
    first, second, third = weather.days
    assert (first.day, first.code, first.t_max, first.t_min) == (date(2026, 12, 22), 3, 7.6, 0.2)
    assert (second.code, second.precip_mm, second.precip_prob) == (51, 0.2, 14)
    # ICON-CH2 has no third day: every field comes from best_match
    assert (third.code, third.t_max, third.t_min, third.precip_mm, third.precip_prob) == (71, 9.5, 1.8, 6.3, 40)


def test_parse_single_model_without_suffix():
    payload = {"current": {}, "daily": {"time": ["2026-12-22"], "weather_code": [0], "temperature_2m_max": [3.0]}}
    weather = parse_weather(payload, datetime(2026, 12, 22))
    assert weather.temperature is None
    assert weather.is_day
    assert (weather.days[0].code, weather.days[0].t_max, weather.days[0].t_min) == (0, 3.0, None)


def test_parse_rejects_missing_forecast():
    with pytest.raises(ValueError):
        parse_weather({"current": {}}, datetime(2026, 12, 22))


def _hourly_payload(start, days):
    times = [start + timedelta(hours=i) for i in range(24 * days)]
    return {
        "daily": {
            "time": [f"{start + timedelta(days=i):%Y-%m-%d}" for i in range(days)],
            "sunshine_duration": [5400.0] * days,
            "wind_gusts_10m_max_best_match": [42.5] * days,
        },
        "hourly": {
            "time": [f"{time:%Y-%m-%dT%H:%M}" for time in times],
            "temperature_2m_meteoswiss_icon_ch2": [1.5] * 24 + [None] * 24 * (days - 1),
            "temperature_2m_best_match": [-3.0] * 24 * days,
            "precipitation": [1.0 if time.hour in (3, 4) else 0.0 for time in times],
        },
    }


def test_parse_hours_sunshine_and_gusts():
    weather = parse_weather(_hourly_payload(datetime(2026, 12, 22), 2), datetime(2026, 12, 22))
    assert (weather.days[0].sunshine_h, weather.days[0].gust_kmh) == (1.5, 42.5)
    assert [weather.hours[i].temperature for i in (0, 23, 24)] == [1.5, 1.5, -3.0]
    assert weather.hours[3] == HourForecast(datetime(2026, 12, 22, 3), 1.5, 1.0)


def test_week_view_draws_curve_and_rain(qapp):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    view = gui.WeekView("Martigny")
    view.resize(784, 468)
    view.set_weather(parse_weather(_hourly_payload(today, 8), datetime.now()))
    # 3:00 is the sum since 2:00 and belongs to the first bar, 4:00 to the second
    assert view._rain_bars(today, 7) == [1.0, 1.0, 0, 0, 0, 0, 0, 0] * 7
    view.grab()
    # without hourly values the columns are still drawn
    view.set_weather(parse_weather({"daily": {"time": [f"{today:%Y-%m-%d}"]}}, datetime.now()))
    view.grab()


def test_days_from_skips_past_days():
    weather = parse_weather(PAYLOAD, datetime(2026, 12, 22))
    assert [d.day.day for d in weather.days_from(date(2026, 12, 23), 5)] == [23, 24]
    assert len(weather.days_from(date(2026, 12, 22), 2)) == 2


def test_build_url_asks_for_both_models():
    url = build_url(46.10276, 7.07245)
    assert "latitude=46.10276" in url
    assert "models=meteoswiss_icon_ch2,best_match" in url
    assert "timezone=auto" in url


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (None, "unknown"),
        (0, "clear"),
        (1, "clear"),
        (2, "partly"),
        (3, "cloudy"),
        (45, "fog"),
        (51, "rain"),
        (63, "rain"),
        (81, "rain"),
        (73, "snow"),
        (86, "snow"),
        (95, "thunder"),
        (99, "thunder"),
    ],
)
def test_icon_kind(code, kind):
    assert icon_kind(code) == kind


# -- GUI ----------------------------------------------------------------------


class FakeWeatherFetcher(gui.WeatherFetcher):
    """Count fetch requests instead of going to the network."""

    def __init__(self):
        super().__init__(0, 0)
        self.calls = 0

    def start(self):
        self.calls += 1


@pytest.fixture
def weather_window(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_PRUNE_ENABLED", "0")
    monkeypatch.setenv("PI_TEMP_START_CLOCK", "0")
    fetcher = FakeWeatherFetcher()
    win = gui.MainWindow(db_path=db_path, reader=_NoReader(), weather_fetcher=fetcher)
    win.resize(800, 480)
    win.show()
    qapp.processEvents()
    yield win, fetcher
    win.shutdown()
    win.close()
    win.deleteLater()


class _NoReader(gui.SensorReader):
    def __init__(self):
        super().__init__(sensor="fake", pin=0)

    def start(self):
        pass


def _strip_center(win) -> QPointF:
    strip = win.clock_widget.weather_strip
    return QPointF(strip.mapToGlobal(strip.rect().center()))


def _weather(fetched: datetime) -> Weather:
    return parse_weather(PAYLOAD, fetched)


def test_window_fetches_weather_on_start(weather_window):
    win, fetcher = weather_window
    assert fetcher.calls == 1
    win._on_weather(_weather(datetime.now()))
    assert win.clock_widget.weather_strip.weather is not None
    assert win.week_view.weather is not None
    assert win._weather_timer.remainingTime() > gui.WEATHER_RETRY_MS


def test_failed_fetch_retries_sooner(weather_window):
    win, _fetcher = weather_window
    win._on_weather_error("offline")
    # coarse Qt timers may run a few percent long
    assert 0 < win._weather_timer.remainingTime() < gui.WEATHER_REFRESH_MS / 2


def test_strip_tap_opens_week_and_tap_returns_to_clock(qapp, weather_window):
    win, _fetcher = weather_window
    win.show_clock()
    qapp.processEvents()
    assert win.clock_widget.weather_strip.isVisible()
    win.on_user_activity(_strip_center(win))
    assert win.is_week_shown()
    win.on_user_activity(QPointF(10, 10))
    assert win.is_clock_shown()


def test_touch_and_synthesized_click_count_as_one_tap(qapp, weather_window):
    win, _fetcher = weather_window
    win.show_clock()
    qapp.processEvents()
    pos = _strip_center(win)
    win.on_user_activity(pos)  # TouchBegin
    win.on_user_activity(pos + QPointF(1, 0))  # mouse press synthesized from it
    assert win.is_week_shown()


def test_tap_elsewhere_on_clock_still_opens_chart(qapp, weather_window):
    win, _fetcher = weather_window
    win.show_clock()
    qapp.processEvents()
    clock = win.clock_widget
    win.on_user_activity(QPointF(clock.mapToGlobal(clock.hours_card.geometry().center())))
    assert win.is_clock_shown()  # the chart opens on release, so a long press can dim instead
    win.on_user_release()
    assert not win.is_clock_shown()
    assert not win.is_week_shown()


def test_idle_from_week_returns_to_clock(weather_window):
    win, _fetcher = weather_window
    win.show_week()
    win._idle_timer.timeout.emit()
    assert win.is_clock_shown()


def test_clock_without_weather_keeps_the_music_button(qapp, weather_window, monkeypatch):
    with_strip, _fetcher = weather_window
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    without = gui.MainWindow(db_path=None, reader=_NoReader())
    without.resize(800, 480)
    without.show()
    try:
        for win in (with_strip, without):
            win.show_clock()
        qapp.processEvents()
        assert not without.clock_widget.weather_strip.isVisible()
        assert without.clock_widget.music_button.isVisible()
        # the button keeps its row, so the cards stay the same
        assert with_strip.clock_widget.hours_card.height() == without.clock_widget.hours_card.height()
    finally:
        without.shutdown()
        without.close()
        without.deleteLater()


@pytest.mark.parametrize("age_hours", [0, 5])
def test_views_paint_fresh_and_stale_weather(qapp, weather_window, age_hours):
    win, _fetcher = weather_window
    win._on_weather(_weather(datetime.now() - timedelta(hours=age_hours)))
    for show in (win.show_clock, win.show_week):
        show()
        qapp.processEvents()
        assert not win.grab().isNull()
