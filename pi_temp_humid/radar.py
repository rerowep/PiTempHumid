"""Precipitation radar of MeteoSwiss on a swisstopo map.

MeteoSwiss publishes the rain rate as open data every five minutes on a
1 km grid; there is no forecast. The grid is projected onto the map and
sorted into colour classes here. Nothing uses Qt, so fetching and drawing
can run in a worker thread.
"""

from __future__ import annotations

import io
import json
import math
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import h5py
import numpy as np

ITEM_URL = "https://data.geo.admin.ch/api/stac/v1/collections/ch.meteoschweiz.ogd-radar-precip/items/{day:%Y%m%d}-ch"
# RZC is the rain rate in mm/h; the collection also holds accumulated products.
PRODUCT = "rzc"
HISTORY = timedelta(hours=2)
MAP_URL = (
    "https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.pixelkarte-farbe/default/current/3857/{zoom}/{column}/{row}.jpeg"
)
TILE_SIZE = 256
# One region pixel is one map pixel at this zoom, about 0.4 km in Switzerland.
MAP_ZOOM = 8
# Map pictures to load, in map pixels per region pixel. At twice this detail
# the map is full of lettering, so closer views enlarge the second one.
MAP_SCALES = (1, 2)
# The region that can be shown, in pixels, and where it starts relative to the
# place. It reaches furthest west and south-west, where most of the weather
# comes from; beyond it for Martigny the map or the radar has gaps.
REGION_LEFT = -580
REGION_TOP = -330
REGION_WIDTH = 960
REGION_HEIGHT = 592
# West and north edge of the radar grid in Swiss LV95 metres, and its cell size.
GRID_EAST = 2_255_000
GRID_NORTH = 1_480_000
GRID_CELL = 1000
GRID_SHAPE = (640, 710)
# Lower limit in mm/h and colour of each class, similar to the MeteoSwiss app.
RATE_COLORS = (
    (0.1, "#a5c8ec"),
    (1, "#5b98e6"),
    (2, "#2459cf"),
    (4, "#1c9a4b"),
    (6, "#7ed03f"),
    (10, "#f8e838"),
    (20, "#f79c1c"),
    (40, "#e2352b"),
    (60, "#b5179e"),
)
LAND_BRIGHTNESS = 0.36
WATER_COLOR = (22, 58, 98)
# How far in pixels the narrow ends of a lake may reach from its wide part.
LAKE_GROW_STEPS = 25
RIVER_COLOR = (38, 84, 128)
# Black lettering of the map is painted over with this; the app writes its own names.
LABEL_BRIGHTNESS = 110
LAND_COLOR = (72, 72, 72)
WORKERS = 4


@dataclass(frozen=True)
class RadarFrame:
    """One radar image: a class number per pixel, 0 for dry, else 1 + index in ``RATE_COLORS``."""

    time: datetime
    classes: bytes


@dataclass(frozen=True)
class MapTile:
    """A map tile; ``x`` and ``y`` are its top left corner in the map picture of the region."""

    x: float
    y: float
    image: bytes


@dataclass(frozen=True)
class Radar:
    fetched: datetime
    frames: tuple[RadarFrame, ...]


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


def region_origin(latitude: float, longitude: float) -> tuple[float, float]:
    """Return the map position of the region's top left corner for a place."""
    x, y = map_position(latitude, longitude)
    return x + REGION_LEFT, y + REGION_TOP


def to_swiss_grid(latitude, longitude):
    """Convert WGS84 degrees to Swiss LV95 metres with swisstopo's approximate formulas.

    Good to a few metres in Switzerland and far better than the 1 km grid
    just outside of it.

    :param latitude: Latitude in decimal degrees, a number or an array.
    :param longitude: Longitude in decimal degrees, a number or an array.
    :returns: East and north coordinate.
    :rtype: tuple
    """
    phi = (latitude * 3600 - 169028.66) / 10000
    lam = (longitude * 3600 - 26782.5) / 10000
    east = 2600072.37 + 211455.93 * lam - 10938.51 * lam * phi - 0.36 * lam * phi**2 - 44.54 * lam**3
    north = 1200147.07 + 308807.95 * phi + 3745.25 * lam**2 + 76.63 * phi**2 - 194.56 * lam**2 * phi + 119.79 * phi**3
    return east, north


def _spread(mask: np.ndarray, steps: int) -> np.ndarray:
    """Grow the true areas of a mask by ``steps`` pixels."""
    for _ in range(steps):
        grown = mask.copy()
        grown[1:] |= mask[:-1]
        grown[:-1] |= mask[1:]
        grown[:, 1:] |= mask[:, :-1]
        grown[:, :-1] |= mask[:, 1:]
        mask = grown
    return mask


def _shrink(mask: np.ndarray, steps: int) -> np.ndarray:
    """Shrink the true areas of a mask by ``steps`` pixels."""
    return ~_spread(~mask, steps)


def darken_map(pixels: np.ndarray) -> np.ndarray:
    """Turn the light map into a dark grey one with blue lakes and rivers.

    :param pixels: RGB values, shape (height, width, 3).
    :type pixels: numpy.ndarray
    :returns: New RGB values of the same shape.
    :rtype: numpy.ndarray
    """
    values = pixels.astype(np.int16)
    brightness = values.mean(axis=2)
    result = np.repeat((brightness[..., None] * LAND_BRIGHTNESS).astype(np.uint8), 3, axis=2)
    colorless = values.max(axis=2) - values.min(axis=2) < 30
    result[_spread((brightness < LABEL_BRIGHTNESS) & colorless, 1)] = LAND_COLOR

    # rivers: the bluer the pixel, the more water colour, which keeps the lines thin
    blueness = values[..., 2] - values[..., 0]
    share = ((blueness - 25) / 60).clip(0, 1)[..., None].astype(np.float32)
    result = (result * (1 - share) + np.array(RIVER_COLOR, np.float32) * share).astype(np.uint8)

    # lakes: pale blue areas, not the pale edges of a river; growing and
    # shrinking them again closes the holes that lettering leaves
    pale = (blueness > 12) & (brightness > 205)
    lakes = _shrink(_spread(_spread(_shrink(pale, 2), 2), 5), 5)
    # river junctions leave small dots: keep only areas with a wide core, and
    # grow that core back to the shore
    core = _shrink(lakes, 3)
    for _ in range(LAKE_GROW_STEPS):
        core = _spread(core, 1) & lakes
    lakes = core
    result[lakes] = WATER_COLOR
    return result


def _download(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "PiTempHumid"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_map(latitude: float, longitude: float, scale: int, timeout: float = 20) -> tuple[MapTile, ...]:
    """Download the map tiles of the region around a place.

    :param latitude: Latitude in decimal degrees.
    :type latitude: float
    :param longitude: Longitude in decimal degrees.
    :type longitude: float
    :param scale: Map pixels per region pixel, one of ``MAP_SCALES``.
    :type scale: int
    :param timeout: Network timeout in seconds.
    :type timeout: float
    :returns: Tiles covering the region.
    :rtype: tuple[MapTile, ...]
    :raises OSError: On network errors.
    """
    left, top = (value * scale for value in region_origin(latitude, longitude))
    zoom = MAP_ZOOM + int(math.log2(scale))
    columns = range(int(left // TILE_SIZE), int((left + REGION_WIDTH * scale) // TILE_SIZE) + 1)
    rows = range(int(top // TILE_SIZE), int((top + REGION_HEIGHT * scale) // TILE_SIZE) + 1)

    def load(number: tuple[int, int]) -> MapTile:
        column, row = number
        image = _download(MAP_URL.format(zoom=zoom, column=column, row=row), timeout)
        return MapTile(column * TILE_SIZE - left, row * TILE_SIZE - top, image)

    with ThreadPoolExecutor(WORKERS) as pool:
        return tuple(pool.map(load, [(column, row) for column in columns for row in rows]))


class RadarSource:
    """Download radar images around one place, keeping the ones already loaded."""

    def __init__(self, latitude: float, longitude: float, timeout: float = 20) -> None:
        self.timeout = timeout
        self._origin = region_origin(latitude, longitude)
        self._frames: dict[str, RadarFrame] = {}
        # flat grid index and weight for each region pixel, computed on first use
        self._cells: tuple[tuple[np.ndarray, np.ndarray], ...] = ()

    def fetch(self) -> Radar:
        """Download the new radar images.

        :returns: Radar images of the last two hours, oldest first.
        :rtype: Radar
        :raises OSError: On network errors.
        :raises ValueError: On an unexpected response.
        """
        files = self._list_files(datetime.now(timezone.utc))
        self._frames = {url: frame for url, frame in self._frames.items() if url in files}
        if not self._cells:
            self._cells = self._pixel_cells()

        def load(url: str) -> None:
            classes = self._draw(_download(url, self.timeout))
            # stored one by one, so a retry after an error only loads the rest
            self._frames[url] = RadarFrame(files[url].astimezone().replace(tzinfo=None), classes)

        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(load, [url for url in files if url not in self._frames]))
        frames = tuple(sorted(self._frames.values(), key=lambda frame: frame.time))
        return Radar(datetime.now(), frames)

    def _list_files(self, now: datetime) -> dict[str, datetime]:
        """Return the URL and UTC time of the radar files of the last two hours."""
        files = {}
        # one item per UTC day; just after midnight the last hours are in yesterday's
        for day in sorted({(now - HISTORY).date(), now.date()}):
            try:
                item = json.loads(_download(ITEM_URL.format(day=day), self.timeout))
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                continue  # today's item does not exist yet
            try:
                assets = {name: asset["href"] for name, asset in item["assets"].items()}
            except (KeyError, TypeError, AttributeError) as exc:
                raise ValueError("unexpected radar response") from exc
            for name, url in assets.items():
                if name.startswith(PRODUCT):
                    # e.g. rzc263582220vl.001.h5: year, day of the year, hour and minute
                    time = datetime.strptime(name[3:12], "%y%j%H%M").replace(tzinfo=timezone.utc)
                    if time >= now - HISTORY:
                        files[url] = time
        if not files:
            raise ValueError("no recent radar images")
        return files

    def _pixel_cells(self) -> tuple[tuple[np.ndarray, np.ndarray], ...]:
        """Return the four nearest grid cells of each region pixel with their bilinear weights."""
        world = 2**MAP_ZOOM * TILE_SIZE
        x = self._origin[0] + np.arange(REGION_WIDTH) + 0.5
        y = self._origin[1] + np.arange(REGION_HEIGHT) + 0.5
        longitude = x / world * 360 - 180
        latitude = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * y / world))))
        east, north = to_swiss_grid(latitude[:, None], longitude[None, :])
        # position in cells, relative to the centre of the north-west one
        column = (east - GRID_EAST) / GRID_CELL - 0.5
        row = (GRID_NORTH - north) / GRID_CELL - 0.5
        left, top = np.floor(column).astype(np.int32), np.floor(row).astype(np.int32)
        right_part, bottom_part = (column - left).astype(np.float32), (row - top).astype(np.float32)
        rows, columns = GRID_SHAPE
        inside = (top >= 0) & (top < rows - 1) & (left >= 0) & (left < columns - 1)
        first = np.where(inside, top * columns + left, 0)
        return tuple(
            (first + down * columns + across, weight * inside)
            for down, across, weight in (
                (0, 0, (1 - bottom_part) * (1 - right_part)),
                (0, 1, (1 - bottom_part) * right_part),
                (1, 0, bottom_part * (1 - right_part)),
                (1, 1, bottom_part * right_part),
            )
        )

    def _draw(self, content: bytes) -> bytes:
        """Project a radar file onto the map and return the class of each pixel."""
        with h5py.File(io.BytesIO(content), "r") as file:
            rates = file["dataset1/data1/data"][()].astype(np.float32)
        if rates.shape != GRID_SHAPE:
            raise ValueError(f"unexpected radar grid {rates.shape}")
        # outside of the radar coverage there is no value
        rates = np.nan_to_num(rates).ravel()
        on_map = np.zeros((REGION_HEIGHT, REGION_WIDTH), dtype=np.float32)
        for index, weight in self._cells:
            on_map += rates.take(index) * weight
        limits = np.array([limit for limit, _color in RATE_COLORS], dtype=np.float32)
        return np.searchsorted(limits, on_map, side="right").astype(np.uint8).tobytes()
