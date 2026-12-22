"""Outdoor weather from Open-Meteo for the clock screen.

Prefers MeteoSwiss ICON-CH2, which covers about five days for Switzerland,
and fills the remaining days from Open-Meteo's ``best_match`` model. The
service needs no API key. Nothing here uses Qt, so fetching can run in a
worker thread and the parsing is easy to test.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime

API_URL = "https://api.open-meteo.com/v1/forecast"
# Earlier models win; later ones fill days or fields the earlier ones lack.
MODELS = ("meteoswiss_icon_ch2", "best_match")
DEFAULT_LATITUDE = 46.10276  # Martigny, as on the raspizero clock
DEFAULT_LONGITUDE = 7.07245
# One day more than the week view shows, so it stays full until the
# first refresh after midnight.
FORECAST_DAYS = 8
CURRENT_FIELDS = ("temperature_2m", "weather_code", "is_day")
DAILY_FIELDS = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_sum",
    "precipitation_probability_max",
)


@dataclass(frozen=True)
class DayForecast:
    day: date
    code: int | None
    t_max: float | None
    t_min: float | None
    precip_mm: float | None
    precip_prob: int | None


@dataclass(frozen=True)
class Weather:
    fetched: datetime
    temperature: float | None
    code: int | None
    is_day: bool
    days: tuple[DayForecast, ...]

    def days_from(self, today: date, count: int) -> tuple[DayForecast, ...]:
        """Return up to ``count`` forecast days starting at ``today``."""
        return tuple(day for day in self.days if day.day >= today)[:count]


def build_url(latitude: float, longitude: float) -> str:
    """Return the Open-Meteo request URL for the given place.

    :param latitude: Latitude in decimal degrees.
    :type latitude: float
    :param longitude: Longitude in decimal degrees.
    :type longitude: float
    :returns: Full request URL.
    :rtype: str
    """
    query = {
        "latitude": f"{latitude:.5f}",
        "longitude": f"{longitude:.5f}",
        "current": ",".join(CURRENT_FIELDS),
        "daily": ",".join(DAILY_FIELDS),
        "models": ",".join(MODELS),
        "timezone": "auto",
        "forecast_days": FORECAST_DAYS,
    }
    return f"{API_URL}?{urllib.parse.urlencode(query, safe=',')}"


def _pick(block: dict, field: str, index: int | None = None):
    """Return ``field`` from the first model that has a value.

    With several models Open-Meteo suffixes the field names with the model
    (``temperature_2m_max_best_match``); single values such as ``current``
    may come without a suffix.
    """
    for key in (*(f"{field}_{model}" for model in MODELS), field):
        value = block.get(key)
        if index is not None:
            value = value[index] if isinstance(value, list) and index < len(value) else None
        if value is not None:
            return value
    return None


def _as_int(value) -> int | None:
    return None if value is None else int(value)


def parse_weather(payload: dict, fetched: datetime) -> Weather:
    """Turn an Open-Meteo response into a :class:`Weather`.

    :param payload: Decoded JSON response.
    :type payload: dict
    :param fetched: When the response was received.
    :type fetched: datetime
    :returns: Current conditions and daily forecast.
    :rtype: Weather
    :raises ValueError: When the response has no daily forecast.
    """
    current = payload.get("current") or {}
    daily = payload.get("daily") or {}
    times = daily.get("time") or []
    if not times:
        raise ValueError("weather response has no daily forecast")
    days = tuple(
        DayForecast(
            day=date.fromisoformat(day),
            code=_as_int(_pick(daily, "weather_code", i)),
            t_max=_pick(daily, "temperature_2m_max", i),
            t_min=_pick(daily, "temperature_2m_min", i),
            precip_mm=_pick(daily, "precipitation_sum", i),
            precip_prob=_as_int(_pick(daily, "precipitation_probability_max", i)),
        )
        for i, day in enumerate(times)
    )
    is_day = _pick(current, "is_day")
    return Weather(
        fetched=fetched,
        temperature=_pick(current, "temperature_2m"),
        code=_as_int(_pick(current, "weather_code")),
        is_day=True if is_day is None else bool(is_day),
        days=days,
    )


def fetch_weather(latitude: float, longitude: float, timeout: float = 20) -> Weather:
    """Download and parse the current weather and forecast.

    :param latitude: Latitude in decimal degrees.
    :type latitude: float
    :param longitude: Longitude in decimal degrees.
    :type longitude: float
    :param timeout: Network timeout in seconds.
    :type timeout: float
    :returns: Current conditions and daily forecast.
    :rtype: Weather
    :raises OSError: On network errors.
    :raises ValueError: On an unexpected response.
    """
    request = urllib.request.Request(build_url(latitude, longitude), headers={"User-Agent": "PiTempHumid"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    return parse_weather(payload, datetime.now())


def icon_kind(code: int | None) -> str:
    """Map a WMO weather code to one of the drawn icon kinds.

    :param code: WMO weather interpretation code, or None if unknown.
    :type code: int | None
    :returns: One of clear, partly, cloudy, fog, rain, snow, thunder, unknown.
    :rtype: str
    """
    if code is None:
        return "unknown"
    if code <= 1:
        return "clear"
    if code == 2:
        return "partly"
    if code == 3:
        return "cloudy"
    if code in (45, 48):
        return "fog"
    if 71 <= code <= 77 or code in (85, 86):
        return "snow"
    if code >= 95:
        return "thunder"
    if 51 <= code <= 67 or 80 <= code <= 82:
        return "rain"
    return "cloudy"
