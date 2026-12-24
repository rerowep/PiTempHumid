"""Precipitation radar images from RainViewer on a swisstopo map.

RainViewer offers the last two hours in ten-minute steps for personal use,
without an API key; there is no forecast. Nothing here uses Qt, so fetching
can run in a worker thread.
"""

from __future__ import annotations

import json
import math
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

FRAMES_URL = "https://api.rainviewer.com/public/weather-maps.json"
# Colour scheme 2 (the free one), smoothed, snow in its own colours.
RADAR_URL = "{path}/{size}/{zoom}/{latitude:.5f}/{longitude:.5f}/2/1_1.png"
MAP_URL = "https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.pixelkarte-grau/default/current/3857/{zoom}/{column}/{row}.jpeg"
# RainViewer serves nothing beyond zoom 7.
RADAR_ZOOM = 7
RADAR_SIZE = 512
MAP_ZOOM = 9  # about 0.2 km per pixel in Switzerland
TILE_SIZE = 256
# Map pixels per radar pixel.
RADAR_SCALE = 2 ** (MAP_ZOOM - RADAR_ZOOM) * TILE_SIZE / RADAR_SIZE
# Area covered with map tiles, in pixels: the whole 800x480 display.
MAP_WIDTH = 800
MAP_HEIGHT = 480
WORKERS = 4


@dataclass(frozen=True)
class RadarFrame:
    time: datetime
    image: bytes


@dataclass(frozen=True)
class MapTile:
    """A map tile; ``x`` and ``y`` are its top left corner relative to the map centre."""

    x: float
    y: float
    image: bytes


@dataclass(frozen=True)
class Radar:
    fetched: datetime
    frames: tuple[RadarFrame, ...]
    tiles: tuple[MapTile, ...]


def map_position(latitude: float, longitude: float) -> tuple[float, float]:
    """Return the Web Mercator pixel position of a place at ``MAP_ZOOM``.

    :param latitude: Latitude in decimal degrees.
    :type latitude: float
    :param longitude: Longitude in decimal degrees.
    :type longitude: float
    :returns: Pixels from the left and top edge of the world map.
    :rtype: tuple[float, float]
    """
    world = 2**MAP_ZOOM * TILE_SIZE
    x = (longitude + 180) / 360 * world
    y = (1 - math.asinh(math.tan(math.radians(latitude))) / math.pi) / 2 * world
    return x, y


def _download(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "PiTempHumid"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


class RadarSource:
    """Download radar images around one place, keeping what does not change."""

    def __init__(self, latitude: float, longitude: float, timeout: float = 20) -> None:
        self.latitude = latitude
        self.longitude = longitude
        self.timeout = timeout
        self._frames: dict[str, RadarFrame] = {}
        self._tiles: tuple[MapTile, ...] = ()

    def fetch(self) -> Radar:
        """Download the new radar images and, the first time, the map.

        A missing map is not an error: the radar is returned without it and
        the next call tries again.

        :returns: Radar images, oldest first, and the map tiles.
        :rtype: Radar
        :raises OSError: On network errors.
        :raises ValueError: On an unexpected response.
        """
        index = json.loads(_download(FRAMES_URL, self.timeout))
        try:
            times = {index["host"] + frame["path"]: frame["time"] for frame in index["radar"]["past"]}
        except (KeyError, TypeError) as exc:
            raise ValueError("unexpected radar response") from exc
        if not times:
            raise ValueError("radar response has no images")
        self._frames = {path: frame for path, frame in self._frames.items() if path in times}

        def load(path: str) -> None:
            url = RADAR_URL.format(
                path=path, size=RADAR_SIZE, zoom=RADAR_ZOOM, latitude=self.latitude, longitude=self.longitude
            )
            # stored one by one, so a retry after an error only loads the rest
            self._frames[path] = RadarFrame(datetime.fromtimestamp(times[path]), _download(url, self.timeout))

        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(load, [path for path in times if path not in self._frames]))
            if not self._tiles:
                try:
                    self._tiles = tuple(pool.map(self._load_tile, self._tile_numbers()))
                except OSError:
                    self._tiles = ()
        frames = tuple(sorted(self._frames.values(), key=lambda frame: frame.time))
        return Radar(datetime.now(), frames, self._tiles)

    def _tile_numbers(self) -> list[tuple[int, int]]:
        x, y = map_position(self.latitude, self.longitude)
        columns = range(int((x - MAP_WIDTH / 2) // TILE_SIZE), int((x + MAP_WIDTH / 2) // TILE_SIZE) + 1)
        rows = range(int((y - MAP_HEIGHT / 2) // TILE_SIZE), int((y + MAP_HEIGHT / 2) // TILE_SIZE) + 1)
        return [(column, row) for column in columns for row in rows]

    def _load_tile(self, number: tuple[int, int]) -> MapTile:
        column, row = number
        x, y = map_position(self.latitude, self.longitude)
        image = _download(MAP_URL.format(zoom=MAP_ZOOM, column=column, row=row), self.timeout)
        return MapTile(column * TILE_SIZE - x, row * TILE_SIZE - y, image)
