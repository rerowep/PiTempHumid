"""Qt touchscreen GUI for pi_temp_humid.

Shows the latest reading and a temperature/humidity chart with pan and zoom,
and switches to a large clock after a period of inactivity. Built for a small
800x480 display running Qt's EGLFS platform: views are switched inside one
window instead of opening new top-level windows.
"""

from __future__ import annotations

import math
import os
import queue
import shlex
import signal
import sqlite3
import sys
import threading
import time
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from urllib.error import HTTPError

import numpy as np
from PySide6.QtCharts import QCategoryAxis, QChart, QChartView, QLineSeries, QValueAxis
from PySide6.QtCore import (
    QDate,
    QDateTime,
    QEasingCurve,
    QEvent,
    QLocale,
    QMargins,
    QObject,
    QPoint,
    QPointF,
    QProcess,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QIcon,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from pi_temp_humid.backlight import LIGHT_CURVE, Backlight, percent_for_light, read_light
from pi_temp_humid.backups import find_overdue
from pi_temp_humid.calls import Call, History, fetch_history, listen, merge, send_seen
from pi_temp_humid.cli import DEFAULT_PIN, cleanup_dht_device, env_float, read_sensor, read_simulated
from pi_temp_humid.hue import DEFAULT_LAMP, Automation, Hue, Lamp, Scene
from pi_temp_humid.onair import OnAir, fetch_onair, split_title
from pi_temp_humid.player import (
    DEFAULT_SPEAKER,
    START_VOLUME,
    STATIONS,
    Player,
    Station,
    cache_dir,
    fetch_logo,
    logo_file,
    make_speaker,
)
from pi_temp_humid.plex import Collection, NotLinkedError, Plex, Track
from pi_temp_humid.radar import (
    MAP_SCALES,
    RATE_COLORS,
    REGION_HEIGHT,
    REGION_LEFT,
    REGION_TOP,
    REGION_WIDTH,
    Radar,
    RadarSource,
    darken_map,
    fetch_map,
    map_position,
    region_origin,
)
from pi_temp_humid.storage import clear_readings, get_recent_readings, init_db, prune_old_readings, save_reading
from pi_temp_humid.weather import (
    DEFAULT_LATITUDE,
    DEFAULT_LONGITUDE,
    RAIN_HORIZON,
    RAIN_STEP,
    DayForecast,
    RainStep,
    Weather,
    fetch_weather,
    icon_kind,
    rain_text,
)

PKG_DIR = os.path.dirname(__file__)

BG_COLOR = "#121212"
TEMP_COLOR = "#ff6b6b"
HUM_COLOR = "#65a6ff"
MUTED_COLOR = "#999999"
# Day and month names on the chart axis and the clock.
FRENCH = QLocale(QLocale.French)

# Readings kept in memory (~6 months at 5 min). The chart itself only gets
# the visible ones, thinned to about one per pixel, so this barely affects
# drawing speed.
MAX_HISTORY = 50000
# Smallest time span the chart can be zoomed into.
MIN_SPAN_MS = 60 * 1000
# Pans or zooms ending at most this many pixels before the live edge keep following.
LIVE_SLACK_PX = 12
TOUCH_HEIGHT = 56
# Candidate time-axis tick spacings in seconds, up to two weeks; longer
# ranges tick on the first of the month.
TICK_STEPS_S = (60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 2 * 86400, 7 * 86400, 14 * 86400)
# Horizontal room one time-axis label needs, so labels never overlap.
TIME_LABEL_PX = 100
# Buttons below the charts and the seconds each one shows.
RANGES = {"Jour": 86400, "Semaine": 7 * 86400, "Mois": 30 * 86400}
DEFAULT_RANGE = "Semaine"
# The trend compares the mean of the last TREND_MEAN_MS with that one TREND_SPAN_MS earlier.
TREND_MEAN_MS = 20 * 60 * 1000
TREND_SPAN_MS = 60 * 60 * 1000
# Smaller changes count as steady; the DHT22 jumps a little between readings.
TEMP_TREND = 0.3
HUM_TREND = 2.0
# Humidity from HUM_DRY to HUM_HUMID (%) is comfortable.
HUM_DRY = 40
HUM_HUMID = 60
ACTIVITY_EVENTS = {QEvent.MouseButtonPress, QEvent.TouchBegin, QEvent.KeyPress, QEvent.Wheel}
RELEASE_EVENTS = {QEvent.MouseButtonRelease, QEvent.TouchEnd}
# Holding a finger this long on the clock toggles dimming instead of opening the chart.
LONG_PRESS_MS = 800
# How often the night schedule is checked.
DIM_CHECK_MS = 30 * 1000
LIGHT_CHECK_MS = 4 * 1000
# share of the way to the brightness that suits the light, taken with each check
LIGHT_STEP = 0.25
# A touch arrives as TouchBegin and then as a synthesized mouse press at the
# same spot; presses this close in time and space count as one tap.
TAP_DEDUP_MS = 400
TAP_DEDUP_PX = 6
WEATHER_REFRESH_MS = 30 * 60 * 1000
WEATHER_RETRY_MS = 5 * 60 * 1000
# Older weather is drawn dimmed: the Pi has probably been offline.
WEATHER_STALE_S = 3 * 3600
STRIP_DAYS = 5
WEEK_DAYS = 7
# While the radar is open, how often to check for a new image.
RADAR_CHECK_MS = 60 * 1000
RADAR_RETRY_MS = 10 * 1000
# MeteoSwiss adds an image every five minutes; ask again when our last request is this old.
RADAR_REFRESH_S = 4 * 60
RADAR_STALE_S = 30 * 60
RADAR_FRAME_MS = 250
RADAR_LAST_FRAME_MS = 2000
# Name, zoom from which it is shown, latitude and longitude.
RADAR_TOWNS = (
    ("Lyon", 1, 45.7640, 4.8357),
    ("Grenoble", 1, 45.1885, 5.7245),
    ("Annecy", 1, 45.8992, 6.1294),
    ("Genève", 1, 46.2044, 6.1432),
    ("Lausanne", 1, 46.5197, 6.6323),
    ("Besançon", 1, 47.2378, 6.0241),
    ("Bern", 1, 46.9480, 7.4474),
    ("Brig", 1, 46.3159, 7.9878),
    ("Aoste", 1, 45.7370, 7.3201),
    ("Sion", 1, 46.2331, 7.3606),
    ("Montreux", 2, 46.4312, 6.9107),
    ("Sierre", 2, 46.2919, 7.5353),
    ("Zermatt", 2, 46.0207, 7.7491),
    ("Chamonix", 2, 45.9237, 6.8694),
    ("Monthey", 4, 46.2546, 6.9540),
    ("St-Maurice", 4, 46.2166, 7.0034),
    ("Verbier", 4, 46.0964, 7.2286),
    ("Orsières", 4, 46.0299, 7.1469),
)
SUN_COLOR = "#ffd166"
CLOUD_COLOR = "#aab3c0"
MUSIC_COLOR = "#4fc3a1"
# Colour temperatures in mirek (warm is high) as they look on the screen.
WHITE_TONES = ((153, "#cfe2ff"), (250, "#fff4e5"), (370, "#ffc98a"), (500, "#ff9d3c"))
LAMP_RETRY_S = 10
# The bridge takes about ten changes of a lamp per second.
LAMP_SEND_S = 0.1
# After a touch, older reports of the bridge must not move the controls back.
LAMP_HOLD_MS = 1500
CALL_COLOR = "#5ccf7a"
WARNING_COLOR = "#ffb74d"
CALL_RETRY_S = 10
HISTORY_S = 60
BACKUP_CHECK_MS = 15 * 60 * 1000
# The end of a call is not reported, so its banner goes after this time.
CALL_SHOW_MS = 40 * 1000
CALLS_LISTED = 8


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _env_flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off", "")


def _now_ms() -> int:
    return QDateTime.currentMSecsSinceEpoch()


def _font(point_size: int, bold: bool = False) -> QFont:
    """Return a font of ``point_size`` as it would be at 96 dpi.

    Sized in pixels so text does not depend on the DPI the display reports;
    on EGLFS that DPI comes from QT_QPA_EGLFS_PHYSICAL_* and is often wrong.
    """
    font = QFont()
    font.setPixelSize(round(point_size * 96 / 72))
    font.setBold(bold)
    return font


def _comfort(hum: float) -> tuple[str, str]:
    """Return the word and colour that rate a relative humidity."""
    if hum < HUM_DRY:
        return "sec", "#ffb454"
    if hum > HUM_HUMID:
        return "humide", "#c792ea"
    return "bon", "#6bd68a"


def _nice_range(low: float, high: float, min_span: float) -> tuple[float, float, int]:
    """Return a value axis on round numbers that contains ``low`` to ``high``.

    :param low: Smallest visible value.
    :type low: float
    :param high: Largest visible value.
    :type high: float
    :param min_span: Smallest range to show, so noise does not fill the chart.
    :type min_span: float
    :returns: Axis start, axis end and number of ticks.
    :rtype: tuple[float, float, int]
    """
    if (missing := min_span - (high - low)) > 0:
        low, high = low - missing / 2, high + missing / 2
    for step in (1, 2, 5, 10, 20, 50):
        start, end = math.floor(low / step) * step, math.ceil(high / step) * step
        if (end - start) / step <= 4:
            break
    return start, end, round((end - start) / step) + 1


def _add_months(day: datetime, months: int) -> datetime:
    years, month = divmod(day.month - 1 + months, 12)
    return day.replace(year=day.year + years, month=month + 1)


def _time_ticks(start_ms: int, end_ms: int, max_ticks: int) -> list[tuple[int, str]]:
    """Return time-axis ticks on round local times, with their labels.

    Ticks fall on whole minutes/hours, midnights, Mondays or the first of a
    month, so a week shows one label per day instead of seven arbitrary
    "dd.MM. HH:mm" timestamps.

    :param start_ms: Start of the visible range (ms since the epoch).
    :type start_ms: int
    :param end_ms: End of the visible range (ms since the epoch).
    :type end_ms: int
    :param max_ticks: Most labels that fit side by side.
    :type max_ticks: int
    :returns: ``(ms, label)`` pairs inside the range, in increasing order.
    :rtype: list[tuple[int, str]]
    """
    span_s = (end_ms - start_ms) / 1000
    start = datetime.fromtimestamp(start_ms / 1000)
    end = datetime.fromtimestamp(end_ms / 1000)
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)

    step_s = next((step for step in TICK_STEPS_S if span_s / step <= max_ticks), None)
    if step_s is None:
        months = next((m for m in (1, 2, 3, 6) if span_s / (m * 30 * 86400) <= max_ticks), None)
        months = months or 12 * math.ceil(span_s / (365 * 86400) / max_ticks)
        align = min(months, 12)
        tick = midnight.replace(day=1, month=(start.month - 1) // align * align + 1)

        def advance(when: datetime) -> datetime:
            return _add_months(when, months)

        def label(when: datetime) -> str:
            return FRENCH.toString(QDate(when.year, when.month, 1), "MMM yyyy")
    else:
        if step_s >= 7 * 86400:
            tick = midnight - timedelta(days=midnight.weekday())  # Monday
        else:
            # Naive local datetimes keep ticks on wall-clock times across DST.
            tick = midnight + timedelta(seconds=step_s * math.ceil((start - midnight).total_seconds() / step_s))

        def advance(when: datetime) -> datetime:
            return when + timedelta(seconds=step_s)

        def label(when: datetime) -> str:
            if step_s >= 7 * 86400:
                return f"{when:%d.%m.}"
            if step_s >= 86400:
                return FRENCH.toString(QDate(when.year, when.month, when.day), "ddd d")
            # a day boundary inside an hourly axis shows the date instead
            return f"{when:%d.%m.}" if when.hour == when.minute == 0 else f"{when:%H:%M}"

    ticks = []
    while tick <= end:
        if tick > start:
            ticks.append((int(tick.timestamp() * 1000), label(tick)))
        tick = advance(tick)
    return ticks


def _clock_font_family() -> str | None:
    """Prefer Helvetica for the flip cards."""
    return "Helvetica" if "Helvetica" in QFontDatabase.families() else None


class FlipCard(QWidget):
    """One split-flap card, like on a mechanical flip clock.

    Setting a new text folds the upper flap down over the old value: first the
    old top half turns down to the hinge, then the new bottom half drops into
    place. The flaps are scaled around the hinge line and shaded as they turn.
    """

    # narrowest and widest card, width / height
    MIN_ASPECT = 1.15
    MAX_ASPECT = 1.7
    FLIP_MS = 600

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.text = ""
        self._old_text = ""
        self._progress = 1.0
        self._faces: dict[str, QPixmap] = {}
        self._anim = QVariantAnimation(self, startValue=0.0, endValue=1.0, duration=self.FLIP_MS)
        self._anim.setEasingCurve(QEasingCurve.InQuad)
        self._anim.valueChanged.connect(self._on_progress)

    def set_text(self, text: str, animate: bool = True) -> None:
        """Show ``text``, flipping from the current value if ``animate``."""
        if text == self.text:
            return
        self._old_text, self.text = self.text, text
        # only the faces of the current flip are ever drawn
        self._faces = {key: face for key, face in self._faces.items() if key in (text, self._old_text)}
        self._anim.stop()
        if animate and self._old_text and self.isVisible():
            self._progress = 0.0
            self._anim.start()
        else:
            self._progress = 1.0
        self.update()

    def _on_progress(self, value: float) -> None:
        self._progress = value
        self.update()

    def resizeEvent(self, event):
        self._faces.clear()
        super().resizeEvent(event)

    def _face(self, text: str) -> QPixmap:
        """Render the complete, unsplit card showing ``text`` (cached per size)."""
        if face := self._faces.get(text):
            return face
        rect = QRectF(self.rect())
        dpr = self.devicePixelRatioF()
        face = QPixmap(int(rect.width() * dpr), int(rect.height() * dpr))
        face.setDevicePixelRatio(dpr)
        face.fill(Qt.transparent)
        width, height = rect.width(), rect.height()
        painter = QPainter(face)
        painter.setRenderHint(QPainter.Antialiasing)
        gradient = QLinearGradient(0, 0, 0, height)
        gradient.setColorAt(0.0, QColor("#3a3a3a"))
        gradient.setColorAt(0.5, QColor("#262626"))
        gradient.setColorAt(0.5001, QColor("#2e2e2e"))
        gradient.setColorAt(1.0, QColor("#1c1c1c"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawRoundedRect(QRectF(0, 0, width, height), height * 0.07, height * 0.07)

        font = QFont(self.font())
        if family := _clock_font_family():
            font.setFamily(family)
        font.setBold(True)
        font.setPixelSize(max(1, int(height * 0.78)))
        if (advance := QFontMetrics(font).horizontalAdvance(text)) > width * 0.86:
            font.setPixelSize(max(1, int(font.pixelSize() * width * 0.86 / advance)))
        painter.setFont(font)
        painter.setPen(QColor("#f2f2f2"))
        painter.drawText(QRectF(0, 0, width, height), Qt.AlignCenter, text)
        painter.end()
        self._faces[text] = face
        return face

    def paintEvent(self, event):
        if not self.text:
            return
        rect = QRectF(self.rect())
        top = QRectF(rect.left(), rect.top(), rect.width(), rect.height() / 2)
        bottom = top.translated(0, top.height())
        hinge = top.bottom()
        new_face = self._face(self.text)
        old_face = self._face(self._old_text) if self._progress < 1 else new_face
        dpr = new_face.devicePixelRatio()

        def draw_half(face: QPixmap, half: QRectF) -> None:
            source = QRectF(0, (half.top() - rect.top()) * dpr, face.width(), half.height() * dpr)
            painter.drawPixmap(half, face, source)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        # what is left once the flap has turned: new top, old bottom
        draw_half(new_face, top)
        draw_half(old_face, bottom)
        if self._progress < 1:
            # first half of the flip: old top turns down; second: new bottom lands
            turn = math.cos(self._progress * math.pi)
            flap, face = (top, old_face) if turn > 0 else (bottom, new_face)
            painter.save()
            painter.translate(0, hinge)
            painter.scale(1, abs(turn))
            painter.translate(0, -hinge)
            draw_half(face, flap)
            path = QPainterPath()
            path.addRoundedRect(rect, rect.height() * 0.07, rect.height() * 0.07)
            clip = QPainterPath()
            clip.addRect(flap)
            painter.fillPath(path.intersected(clip), QColor(0, 0, 0, int(160 * (1 - abs(turn)))))
            painter.restore()

        # the gap between the flaps and the hinge notches on both sides
        gap = max(2.0, rect.height() * 0.012)
        painter.fillRect(QRectF(rect.left(), hinge - gap / 2, rect.width(), gap), QColor(BG_COLOR))
        notch_w, notch_h = rect.width() * 0.025, rect.height() * 0.09
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#0b0b0b"))
        for x in (rect.left() - notch_w / 2, rect.right() - notch_w / 2):
            painter.drawRoundedRect(QRectF(x, hinge - notch_h / 2, notch_w, notch_h), notch_w / 2, notch_w / 2)


def _draw_note(painter: QPainter, center: QPointF, size: float, color: str) -> None:
    """Draw a pair of eighth notes; the clock's font may not have the symbol."""
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(color))
    left, right = center.x() - size * 0.3, center.x() + size * 0.3
    top, bottom = center.y() - size * 0.45, center.y() + size * 0.35
    stem = size * 0.09
    for x in (left, right):
        painter.drawEllipse(QPointF(x - size * 0.1, bottom), size * 0.17, size * 0.13)
        painter.drawRect(QRectF(x - stem / 2 + size * 0.025, top, stem, bottom - top))
    painter.drawRect(QRectF(left, top, right - left, size * 0.17))


def _white_color(mirek: float) -> QColor:
    """Return how a white tone looks on the screen."""
    mirek = max(WHITE_TONES[0][0], min(WHITE_TONES[-1][0], mirek))
    for (low, cold), (high, warm) in zip(WHITE_TONES, WHITE_TONES[1:], strict=False):
        if mirek <= high:
            share, a, b = (mirek - low) / (high - low), QColor(cold), QColor(warm)
            return QColor(*(round(x + (y - x) * share) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3], strict=True)))
    return QColor(WHITE_TONES[-1][1])


def _xy_to_color(x: float, y: float) -> QColor:
    """Convert a CIE 1931 colour point to its brightest screen colour."""
    big_x, big_z = x / max(y, 1e-4), (1 - x - y) / max(y, 1e-4)
    linear = (
        3.2406 * big_x - 1.5372 - 0.4986 * big_z,
        -0.9689 * big_x + 1.8758 + 0.0415 * big_z,
        0.0557 * big_x - 0.2040 + 1.0570 * big_z,
    )
    top = max(*linear, 1e-6)
    channels = (max(0.0, value / top) for value in linear)
    return QColor.fromRgbF(*(12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in channels))


def _color_to_xy(color: QColor) -> tuple[float, float]:
    """Convert a screen colour to a CIE 1931 colour point."""
    channels = (color.redF(), color.greenF(), color.blueF())
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    total = x + y + 0.0193 * r + 0.1192 * g + 0.9505 * b
    return round(x / total, 4), round(y / total, 4)


def _lamp_color(lamp: Lamp) -> QColor:
    """Return the colour the lamp shines in."""
    if lamp.mirek is not None:
        return _white_color(lamp.mirek)
    return _xy_to_color(*lamp.xy) if lamp.xy is not None else _white_color(370)


def _draw_bulb(painter: QPainter, center: QPointF, size: float, color: QColor, lit: bool) -> None:
    """Draw a light bulb, filled and with rays while it is lit."""
    radius, line = size * 0.27, max(2.0, size * 0.06)
    middle = center - QPointF(0, size * 0.06)
    painter.setPen(QPen(color, line, Qt.SolidLine, Qt.RoundCap))
    painter.setBrush(color if lit else Qt.NoBrush)
    painter.drawEllipse(middle, radius, radius)
    for row in (1.35, 1.75):
        y = middle.y() + radius * row
        painter.drawLine(QPointF(center.x() - radius * 0.45, y), QPointF(center.x() + radius * 0.45, y))
    for step in range(5) if lit else ():
        angle = math.pi * (1 + step / 4)
        ray = QPointF(math.cos(angle), math.sin(angle))
        painter.drawLine(middle + ray * radius * 1.35, middle + ray * radius * 1.7)


class LampButton(QWidget):
    """Lamp at the end of the weather row, in the colour it shines in.

    A tap switches it, holding it opens its page; :class:`MainWindow` handles both.
    """

    def __init__(self, parent: QWidget | None = None, name: str = "") -> None:
        super().__init__(parent)
        self.name = name  # shown below the lamp, to tell several apart
        self.lamp: Lamp | None = None

    def set_lamp(self, lamp: Lamp | None) -> None:
        """Show the lamp, or a dark one while the bridge cannot be reached."""
        if lamp != self.lamp:
            self.lamp = lamp
            self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#1b1b1b"))
        painter.drawRoundedRect(QRectF(self.rect()), self.height() * 0.12, self.height() * 0.12)
        usable = self.lamp is not None and self.lamp.reachable
        lit = usable and self.lamp.on
        color = _lamp_color(self.lamp) if lit else QColor(MUTED_COLOR if usable else "#444444")
        center, size = QRectF(self.rect()).center(), self.width() * 0.8
        if self.name:
            center, size = center - QPointF(0, self.height() * 0.11), size * 0.8
            label = QRectF(2, self.height() * 0.72, self.width() - 4, self.height() * 0.24)
            _draw_text(painter, label, self.name, self.height() * 0.17, "#ffffff" if lit else MUTED_COLOR)
        _draw_bulb(painter, center, size, color, lit)


class MusicButton(QWidget):
    """Note beside the weather strip, or a picture of what plays; opens the music page.

    :class:`MainWindow` handles the tap.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.active = False
        self.picture: QImage | None = None

    def set_picture(self, picture: QImage | None) -> None:
        """Show the cover or station that plays, or the note without one."""
        self.picture = picture
        self.update()

    def set_active(self, active: bool) -> None:
        if active != self.active:
            self.active = active
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#1b1b1b"))
        painter.drawRoundedRect(QRectF(self.rect()), self.height() * 0.12, self.height() * 0.12)
        if self.picture is not None:
            shape = QPainterPath()
            shape.addRoundedRect(QRectF(self.rect()), self.height() * 0.12, self.height() * 0.12)
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.setClipPath(shape)
            _draw_cover(painter, QRectF(self.rect()), self.picture)
            return
        color = MUSIC_COLOR if self.active else MUTED_COLOR
        _draw_note(painter, QRectF(self.rect()).center(), self.width() * 0.5, color)


class MissedButton(QWidget):
    """Missed calls and new messages since the last look; :class:`MainWindow` opens their page."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.labels: list[str] = []

    def set_counts(self, missed: int, messages: int) -> None:
        self.labels = [
            f"{count} {word}{'s' if count > 1 else ''}"
            for count, word in ((missed, "manqué"), (messages, "message"))
            if count
        ]
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        height = self.height()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#2b2115"))
        painter.drawRoundedRect(QRectF(self.rect()), height * 0.12, height * 0.12)
        line, text_h = height * 0.2, height * 0.2 * len(self.labels)
        center = QPointF(self.width() / 2, (height * 0.94 - text_h) / 2)
        _draw_handset(painter, center, height * (0.5 if len(self.labels) == 1 else 0.4), WARNING_COLOR)
        for index, label in enumerate(self.labels):
            row = QRectF(0, height * 0.94 - text_h + index * line, self.width(), line)
            _draw_text(painter, row, label, height * 0.145, "#ffffff", bold=True)


def _draw_thermometer(painter: QPainter, center: QPointF, size: float, color: QColor) -> None:
    painter.setPen(Qt.NoPen)
    painter.setBrush(color)
    stem, bulb = size * 0.24, size * 0.23
    painter.drawRoundedRect(QRectF(center.x() - stem / 2, center.y() - size / 2, stem, size * 0.8), stem / 2, stem / 2)
    painter.drawEllipse(QPointF(center.x(), center.y() + size / 2 - bulb), bulb, bulb)


def _draw_drop(painter: QPainter, center: QPointF, size: float, color: QColor) -> None:
    radius = size * 0.31
    middle = QPointF(center.x(), center.y() + size / 2 - radius)
    tip = QPointF(center.x(), center.y() - size / 2)
    drop = QPainterPath(tip)
    drop.cubicTo(
        tip + QPointF(radius * 0.3, size * 0.2), middle + QPointF(radius, -radius), middle + QPointF(radius, 0)
    )
    drop.arcTo(QRectF(middle.x() - radius, middle.y() - radius, 2 * radius, 2 * radius), 0, -180)
    drop.cubicTo(middle + QPointF(-radius, -radius), tip + QPointF(-radius * 0.3, size * 0.2), tip)
    painter.setPen(Qt.NoPen)
    painter.fillPath(drop, color)


class InfoTile(QWidget):
    """Short text on the clock, with a symbol in front of a reading."""

    TEXT_RATIO = 0.54  # text height / tile height

    def __init__(self, parent: QWidget | None = None, draw_icon=None, color: str = "#ffffff") -> None:
        super().__init__(parent)
        self.text = ""
        self._draw_icon = draw_icon
        self._color = QColor(color)

    def set_text(self, text: str) -> None:
        if text != self.text:
            self.text = text
            self.update()

    def _fit(self) -> tuple[int, float, float]:
        """Return font size, text width and icon width; a long date gets a smaller font."""
        icon = self.height() * 0.5 if self._draw_icon is not None else 0.0
        room = self.width() - self.height() * 0.4 - icon
        font = QFont()
        font.setBold(True)
        font.setPixelSize(max(1, int(self.height() * self.TEXT_RATIO)))
        while font.pixelSize() > 1 and QFontMetrics(font).horizontalAdvance(self.text) > room:
            font.setPixelSize(font.pixelSize() - 1)
        return font.pixelSize(), QFontMetrics(font).horizontalAdvance(self.text), icon

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        height = self.height()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#1b1b1b"))
        painter.drawRoundedRect(QRectF(self.rect()), height * 0.18, height * 0.18)
        size, text_width, icon = self._fit()
        left = (self.width() - text_width - icon) / 2
        if self._draw_icon is not None:
            self._draw_icon(painter, QPointF(left + icon * 0.3, height / 2), height * 0.58, self._color)
        # a little wider than measured, so that rounding never cuts the last letter
        text = QRectF(left + icon, 0, text_width + 4, height)
        _draw_text(painter, text, self.text, size, "#ffffff", bold=True, align=Qt.AlignLeft | Qt.AlignVCenter)


class ClockFace(QWidget):
    """Hours and minutes flip cards with the date and last reading below.

    Placed by hand instead of with a layout so the tiles line up with
    the card edges and scale with the cards.
    """

    MARGIN = 16
    CARD_GAP = 24
    INFO_RATIO = 0.19  # height of date and readings / card height
    INFO_SPACING = 12
    STRIP_RATIO = 0.3  # weather strip height / card height
    STRIP_SPACING = 12
    BAR_RATIO = 0.16  # height of the rain and backup bars / card height, only while they are shown
    BAR_SPACING = 12
    TILE_GAP = 10  # between tiles side by side

    def __init__(
        self,
        parent: QWidget | None = None,
        show_weather: bool = False,
        lamps: tuple[str, ...] = (),
        show_climate: bool = True,
    ) -> None:
        super().__init__(parent)
        self.hours_card = FlipCard(self)
        self.minutes_card = FlipCard(self)
        self.date_tile = InfoTile(self)
        self.temp_tile = InfoTile(self, _draw_thermometer, TEMP_COLOR)
        self.hum_tile = InfoTile(self, _draw_drop, HUM_COLOR)
        for tile in (self.temp_tile, self.hum_tile):
            tile.setVisible(show_climate)
        self.weather_strip = WeatherStrip(self)
        self.weather_strip.setVisible(show_weather)
        self.rain_bar = RainBar(self)
        self.rain_bar.hide()
        self.backup_bar = BackupBar(self)
        self.backup_bar.hide()
        self.music_button = MusicButton(self)
        self.lamp_buttons = [LampButton(self, name if len(lamps) > 1 else "") for name in lamps]
        self.missed_button = MissedButton(self)
        self.missed_button.hide()

    def set_missed(self, missed: int, messages: int) -> None:
        """Show how many calls were missed, or give the room back to the weather when there are none."""
        self.missed_button.set_counts(missed, messages)
        if bool(missed or messages) != self.missed_button.isVisibleTo(self):
            self.missed_button.setVisible(bool(missed or messages))
            self._place_children()

    def set_rain(self, steps: tuple[RainStep, ...], now: datetime) -> None:
        """Show the rain bar, or give its room back to the cards when ``steps`` is empty."""
        self.rain_bar.set_steps(steps, now)
        if bool(steps) != self.rain_bar.isVisibleTo(self):
            self.rain_bar.setVisible(bool(steps))
            self._place_children()

    def set_overdue(self, overdue: list[tuple[str, int]]) -> None:
        """Show which backups are too old, or give the room back to the cards when there are none."""
        self.backup_bar.set_overdue(overdue)
        if bool(overdue) != self.backup_bar.isVisibleTo(self):
            self.backup_bar.setVisible(bool(overdue))
            self._place_children()

    def set_info(self, date_text: str, temp: float | None, hum: float | None) -> None:
        """Show the date and the last reading, if there is one."""
        self.date_tile.set_text(date_text)
        self.temp_tile.set_text("–" if temp is None else f"{temp:.1f}°")
        self.hum_tile.set_text("–" if hum is None else f"{hum:.0f} %")

    def resizeEvent(self, event):
        self._place_children()
        super().resizeEvent(event)

    def _place_children(self) -> None:
        width, height = self.width() - 2 * self.MARGIN, self.height() - 2 * self.MARGIN
        # isVisibleTo: the clock itself may still be hidden behind the chart
        bars = [bar for bar in (self.rain_bar, self.backup_bar) if bar.isVisibleTo(self)]
        card_h = min(
            (width - self.CARD_GAP) / 2 / FlipCard.MIN_ASPECT,
            (height - self.INFO_SPACING - self.STRIP_SPACING - len(bars) * self.BAR_SPACING)
            / (1 + self.INFO_RATIO + self.STRIP_RATIO + len(bars) * self.BAR_RATIO),
        )
        card_w = min((width - self.CARD_GAP) / 2, card_h * FlipCard.MAX_ASPECT)
        info_h = card_h * self.INFO_RATIO
        strip_h = card_h * self.STRIP_RATIO
        bar_h = card_h * self.BAR_RATIO
        bars_h = len(bars) * (self.BAR_SPACING + bar_h)
        left = (self.width() - 2 * card_w - self.CARD_GAP) / 2
        content_h = card_h + self.INFO_SPACING + info_h + bars_h + self.STRIP_SPACING + strip_h
        top = (self.height() - content_h) / 2
        right = left + card_w + self.CARD_GAP
        info_top = top + card_h + self.INFO_SPACING
        self.hours_card.setGeometry(QRectF(left, top, card_w, card_h).toRect())
        self.minutes_card.setGeometry(QRectF(right, top, card_w, card_h).toRect())
        bar_top = info_top + info_h + self.BAR_SPACING
        for bar in bars:
            bar.setGeometry(QRectF(left, bar_top, 2 * card_w + self.CARD_GAP, bar_h).toRect())
            bar_top += bar_h + self.BAR_SPACING
        strip_top = info_top + info_h + bars_h + self.STRIP_SPACING
        row = QRectF(left, strip_top, 2 * card_w + self.CARD_GAP, strip_h)
        # the buttons are squares at the end of the weather row
        buttons = [*reversed(self.lamp_buttons), self.music_button]
        if self.missed_button.isVisibleTo(self):
            buttons.append(self.missed_button)
        for button in buttons:
            button.setGeometry(QRectF(row.right() - strip_h, strip_top, strip_h, strip_h).toRect())
            row.setRight(row.right() - strip_h - self.TILE_GAP)
        self.weather_strip.setGeometry(row.toRect())
        date_w = card_w if self.temp_tile.isVisibleTo(self) else 2 * card_w + self.CARD_GAP
        self.date_tile.setGeometry(QRectF(left, info_top, date_w, info_h).toRect())
        half = (card_w - self.TILE_GAP) / 2
        for tile, x in ((self.temp_tile, right), (self.hum_tile, right + card_w - half)):
            tile.setGeometry(QRectF(x, info_top, half, info_h).toRect())


def _press_position(event: QEvent) -> QPointF | None:
    """Return the screen position of a click or touch, or None for other events."""
    if event.type() == QEvent.MouseButtonPress:
        return event.globalPosition()
    if event.type() == QEvent.TouchBegin and event.points():
        return event.points()[0].globalPosition()
    return None


def _hit(widget: QWidget, global_pos: QPointF | None) -> bool:
    """Tell whether a screen position lies on ``widget`` while it is visible."""
    return (
        global_pos is not None
        and widget.isVisible()
        and widget.rect().contains(widget.mapFromGlobal(global_pos.toPoint()))
    )


def _env_minutes(name: str, default: str) -> int:
    """Read an ``HH:MM`` time of day as minutes after midnight."""
    for text in (os.environ.get(name, default), default):
        try:
            hours, minutes = (int(part) for part in text.strip().split(":"))
        except ValueError:
            continue
        if 0 <= hours < 24 and 0 <= minutes < 60:
            return hours * 60 + minutes
    return 0


def _in_window(minute: int, start: int, end: int) -> bool:
    """Tell whether ``minute`` of the day lies in ``[start, end)``, which may wrap past midnight."""
    if start <= end:
        return start <= minute < end
    return minute >= start or minute < end


def _format_temp(value: float | None) -> str:
    return "–" if value is None else f"{round(value)}°"


def _draw_text(
    painter: QPainter,
    rect: QRectF,
    text: str,
    pixel_size: float,
    color: str,
    bold: bool = False,
    align: Qt.AlignmentFlag = Qt.AlignCenter,
) -> None:
    font = QFont()
    font.setPixelSize(max(1, int(pixel_size)))
    font.setBold(bold)
    painter.setFont(font)
    painter.setPen(QColor(color))
    painter.drawText(rect, align, text)


def _cloud_path(rect: QRectF) -> QPainterPath:
    x, y, w, h = rect.left(), rect.top(), rect.width(), rect.height()
    path = QPainterPath()
    # winding fill merges the overlapping puffs; the default odd-even rule cuts holes
    path.setFillRule(Qt.WindingFill)
    path.addRoundedRect(QRectF(x, y + h * 0.45, w, h * 0.55), h * 0.27, h * 0.27)
    path.addEllipse(QRectF(x + w * 0.1, y + h * 0.22, w * 0.42, h * 0.62))
    path.addEllipse(QRectF(x + w * 0.36, y, w * 0.52, h * 0.8))
    return path.simplified()


def _draw_sun(painter: QPainter, rect: QRectF) -> None:
    center, size = rect.center(), min(rect.width(), rect.height())
    painter.setPen(QPen(QColor(SUN_COLOR), max(1.5, size * 0.07), Qt.SolidLine, Qt.RoundCap))
    for step in range(8):
        angle = step * math.pi / 4
        dx, dy = math.cos(angle), math.sin(angle)
        painter.drawLine(
            QPointF(center.x() + dx * size * 0.34, center.y() + dy * size * 0.34),
            QPointF(center.x() + dx * size * 0.48, center.y() + dy * size * 0.48),
        )
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(SUN_COLOR))
    painter.drawEllipse(center, size * 0.25, size * 0.25)


def _draw_moon(painter: QPainter, rect: QRectF) -> None:
    center, radius = rect.center(), min(rect.width(), rect.height()) * 0.34
    disc, bite = QPainterPath(), QPainterPath()
    disc.addEllipse(center, radius, radius)
    bite.addEllipse(QPointF(center.x() + radius * 0.55, center.y() - radius * 0.35), radius * 0.85, radius * 0.85)
    painter.setPen(Qt.NoPen)
    painter.fillPath(disc.subtracted(bite), QColor("#e6e6e6"))


def draw_weather_icon(painter: QPainter, rect: QRectF, kind: str, is_day: bool = True) -> None:
    """Draw a simple weather symbol into ``rect``.

    Drawn with shapes instead of an emoji font, which the Pi's EGLFS setup
    may not have.

    :param painter: Active painter.
    :type painter: QPainter
    :param rect: Area to draw into; the icon is centred in its largest square.
    :type rect: QRectF
    :param kind: Icon kind from :func:`pi_temp_humid.weather.icon_kind`.
    :type kind: str
    :param is_day: Draw a moon instead of the sun when False.
    :type is_day: bool
    """
    size = min(rect.width(), rect.height())
    box = QRectF(rect.center().x() - size / 2, rect.center().y() - size / 2, size, size)
    x, y = box.left(), box.top()
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    sky = _draw_sun if is_day else _draw_moon
    if kind == "clear":
        sky(painter, box)
    elif kind == "partly":
        sky(painter, QRectF(x, y, size * 0.7, size * 0.7))
        painter.fillPath(
            _cloud_path(QRectF(x + size * 0.22, y + size * 0.38, size * 0.78, size * 0.5)), QColor(CLOUD_COLOR)
        )
    else:
        has_extra = kind in ("rain", "snow", "thunder", "fog")
        cloud = QRectF(x + size * 0.05, y + size * (0.12 if has_extra else 0.2), size * 0.9, size * 0.58)
        painter.fillPath(_cloud_path(cloud), QColor(CLOUD_COLOR))
        below = cloud.bottom() + size * 0.08
        if kind == "rain":
            painter.setPen(QPen(QColor(HUM_COLOR), max(1.5, size * 0.07), Qt.SolidLine, Qt.RoundCap))
            for i in range(3):
                left = x + size * (0.28 + 0.2 * i)
                painter.drawLine(QPointF(left, below), QPointF(left - size * 0.07, below + size * 0.18))
        elif kind == "snow":
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#f2f2f2"))
            for i in range(3):
                painter.drawEllipse(QPointF(x + size * (0.28 + 0.22 * i), below + size * 0.1), size * 0.05, size * 0.05)
        elif kind == "thunder":
            bolt = QPainterPath(QPointF(x + size * 0.55, below - size * 0.04))
            for px, py in ((0.38, 0.16), (0.52, 0.16), (0.44, 0.3), (0.64, 0.1), (0.5, 0.1)):
                bolt.lineTo(QPointF(x + size * px, below + size * py))
            bolt.closeSubpath()
            painter.fillPath(bolt, QColor(SUN_COLOR))
        elif kind == "fog":
            painter.setPen(QPen(QColor(CLOUD_COLOR), max(1.5, size * 0.06), Qt.SolidLine, Qt.RoundCap))
            for i in range(2):
                line_y = below + size * 0.08 * i
                painter.drawLine(QPointF(x + size * 0.15, line_y), QPointF(x + size * 0.85, line_y))
    painter.restore()


def _is_stale(weather: Weather) -> bool:
    return (datetime.now() - weather.fetched).total_seconds() > WEATHER_STALE_S


def _day_name(day) -> str:
    return FRENCH.toString(QDate(day.year, day.month, day.day), "ddd")


class WeatherStrip(QWidget):
    """One row under the clock: outdoor weather now and the next few days.

    Tapping it opens the week view; :class:`MainWindow` handles the tap.
    """

    NOW_UNITS = 1.9  # width of the "now" cell relative to a day cell

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.weather: Weather | None = None

    def set_weather(self, weather: Weather | None) -> None:
        self.weather = weather
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        height, width = self.height(), self.width()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#1b1b1b"))
        painter.drawRoundedRect(QRectF(0, 0, width, height), height * 0.12, height * 0.12)
        if self.weather is None:
            _draw_text(painter, QRectF(0, 0, width, height), "Météo …", height * 0.3, MUTED_COLOR)
            return
        if _is_stale(self.weather):
            painter.setOpacity(0.45)
        days = self.weather.days_from(datetime.now().date(), STRIP_DAYS)
        unit = width / (self.NOW_UNITS + max(1, len(days)))
        now_w = unit * self.NOW_UNITS
        pad = height * 0.1

        icon = QRectF(pad, pad, height - 2 * pad, height - 2 * pad)
        draw_weather_icon(painter, icon, icon_kind(self.weather.code), self.weather.is_day)
        temp = "–" if self.weather.temperature is None else f"{self.weather.temperature:.1f}°"
        text_rect = QRectF(icon.right(), 0, now_w - icon.right() - pad / 2, height)
        size = height * 0.36
        font = QFont()
        font.setBold(True)
        font.setPixelSize(max(1, int(size)))
        # a long value such as -12.3° gets a smaller font instead of being cut off
        size *= min(1.0, text_rect.width() * 0.95 / max(1, QFontMetrics(font).horizontalAdvance(temp)))
        _draw_text(painter, text_rect, temp, size, "#ffffff", bold=True)

        painter.setPen(QPen(QColor("#2c2c2c"), 1))
        for index, day in enumerate(days):
            left = now_w + index * unit
            painter.setPen(QPen(QColor("#2c2c2c"), 1))
            painter.drawLine(QPointF(left, pad), QPointF(left, height - pad))
            _draw_text(
                painter, QRectF(left, pad * 0.5, unit, height * 0.3), _day_name(day.day), height * 0.2, MUTED_COLOR
            )
            body_top = height * 0.34
            body_h = height - body_top - pad * 0.6
            draw_weather_icon(painter, QRectF(left + unit * 0.04, body_top, unit * 0.46, body_h), icon_kind(day.code))
            temps = QRectF(left + unit * 0.5, body_top, unit * 0.48, body_h / 2)
            _draw_text(painter, temps, _format_temp(day.t_max), height * 0.2, "#ffffff", bold=True)
            _draw_text(painter, temps.translated(0, body_h / 2), _format_temp(day.t_min), height * 0.2, MUTED_COLOR)


class RainBar(QWidget):
    """Rain or snow of the next two hours: a short text and one bar per 15 minutes.

    Tapping it opens the radar; :class:`MainWindow` handles the tap.
    """

    FULL_MM = 1.5  # a step this wet fills the height
    TEXT_RATIO = 0.56

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.steps: tuple[RainStep, ...] = ()
        self.text = ""

    def set_steps(self, steps: tuple[RainStep, ...], now: datetime) -> None:
        self.steps, self.text = steps, rain_text(steps, now)
        self.update()

    def paintEvent(self, event):
        if not self.steps:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        width, height = self.width(), self.height()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#16263a"))
        painter.drawRoundedRect(QRectF(0, 0, width, height), height * 0.22, height * 0.22)
        pad = height * 0.12
        icon = QRectF(pad * 2, pad, height - 2 * pad, height - 2 * pad)
        snow = next(step.snow for step in self.steps if step.is_wet)
        draw_weather_icon(painter, icon, "snow" if snow else "rain")
        text_left = icon.right() + pad * 2
        text_rect = QRectF(text_left, 0, width * self.TEXT_RATIO - text_left, height)
        _draw_text(painter, text_rect, self.text, height * 0.5, "#ffffff", True, Qt.AlignLeft | Qt.AlignVCenter)

        left = width * self.TEXT_RATIO
        # one more than fits the horizon, as the current step has already begun
        slot = (width - pad * 3 - left) / (RAIN_HORIZON // RAIN_STEP + 1)
        room = height - 2 * pad
        painter.setPen(Qt.NoPen)
        for index, step in enumerate(self.steps):
            bar_h = max(2.0, room * min(1.0, step.mm / self.FULL_MM) ** 0.5)
            painter.setBrush(QColor(HUM_COLOR if step.is_wet else "#33475f"))
            painter.drawRoundedRect(QRectF(left + index * slot, height - pad - bar_h, slot * 0.75, bar_h), 2, 2)


class BackupBar(QWidget):
    """Names the computers whose last backup is too old."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.text = ""

    def set_overdue(self, overdue: list[tuple[str, int]]) -> None:
        names = ", ".join(f"{name} ({days} jours)" for name, days in overdue)
        self.text = f"Sauvegarde en retard : {names}" if overdue else ""
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        height = self.height()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#2b2115"))
        painter.drawRoundedRect(QRectF(self.rect()), height * 0.22, height * 0.22)
        row = QRectF(self.rect()).adjusted(height * 0.4, 0, -height * 0.4, 0)
        font = QFont()
        font.setBold(True)
        font.setPixelSize(max(1, int(height * 0.5)))
        # several names get a smaller font, many are cut off
        scale = max(0.7, min(1.0, row.width() * 0.97 / max(1, QFontMetrics(font).horizontalAdvance(self.text))))
        _draw_line(painter, row, self.text, max(1, int(height * 0.5 * scale)), WARNING_COLOR, True)


def _draw_line(painter: QPainter, rect: QRectF, text: str, size: int, color: str, bold: bool = False) -> None:
    """Draw one left-aligned line, shortened with an ellipsis if need be."""
    font = QFont()
    font.setPixelSize(size)
    font.setBold(bold)
    text = QFontMetrics(font).elidedText(text, Qt.ElideRight, int(rect.width()))
    _draw_text(painter, rect, text, size, color, bold, Qt.AlignLeft | Qt.AlignVCenter)


def _draw_cover(painter: QPainter, rect: QRectF, cover: QImage | None) -> None:
    """Draw a cover, or a note in its place."""
    if cover is None:
        painter.fillRect(rect, QColor("#262626"))
        _draw_note(painter, rect.center(), rect.height() * 0.4, "#666666")
    else:
        # the middle of pictures that are not square
        side = min(cover.width(), cover.height())
        painter.drawImage(rect, cover, QRectF((cover.width() - side) / 2, (cover.height() - side) / 2, side, side))


def _draw_close(painter: QPainter, rect: QRectF, pressed: bool = False) -> None:
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#3a3a3a" if pressed else "#1d1d1d"))
    painter.drawRoundedRect(rect, 10, 10)
    painter.setPen(QPen(QColor("#ffffff"), 3, Qt.SolidLine, Qt.RoundCap))
    for side in (-1, 1):
        arm = QPointF(9 * side, 9)
        painter.drawLine(rect.center() - arm, rect.center() + arm)


def _thin(points: list[QPointF], limit: int) -> list[QPointF]:
    """Reduce ``points`` to about ``limit``, keeping the peaks.

    Taking every n-th point would lose short dips such as an open window.

    :param points: Points in increasing order of time.
    :type points: list[QPointF]
    :param limit: Number of points that are enough to draw the line.
    :type limit: int
    :returns: First and last point, and the lowest and highest one of each section.
    :rtype: list[QPointF]
    """
    if len(points) <= limit:
        return points
    values = [point.y() for point in points]
    size = math.ceil(2 * len(points) / limit)
    keep = {0, len(points) - 1}
    # the end points may lie outside of the visible range: they must not hide a peak inside
    for start in range(1, len(points) - 1, size):
        section = range(start, min(start + size, len(points) - 1))
        keep.add(min(section, key=values.__getitem__))
        keep.add(max(section, key=values.__getitem__))
    return [points[index] for index in sorted(keep)]


class ValueTile(QWidget):
    """Large current value with its trend and the lowest and highest value on the chart."""

    HEIGHT = 72
    VALUE_SIZE = 40
    VALUE_HEIGHT = 42
    RANGE_SIZE = 19
    ARROW_WIDTH = 28
    GAP = 12

    def __init__(self, caption: str, unit: str, color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.caption = caption
        self.unit = unit
        self.color = color
        self.value: float | None = None
        self.trend: int | None = None
        self.extremes: tuple[float, float] | None = None
        self.rating: tuple[str, str] | None = None
        self.setFixedHeight(self.HEIGHT)

    def set_values(self, value: float | None, trend: int | None, rating: tuple[str, str] | None = None) -> None:
        """Show a new reading.

        :param value: Current value, or None without data.
        :type value: float | None
        :param trend: 1 rising, 0 steady, -1 falling, None unknown.
        :type trend: int | None
        :param rating: Word and colour shown behind the caption.
        :type rating: tuple[str, str] | None
        """
        self.value, self.trend, self.rating = value, trend, rating
        self.update()

    def set_extremes(self, extremes: tuple[float, float] | None) -> None:
        """Show the lowest and highest value of the time range on the chart."""
        if extremes != self.extremes:
            self.extremes = extremes
            self.update()

    def _value_text(self) -> str:
        return "–" if self.value is None else f"{self.value:.1f}{self.unit}"

    def _range_lines(self) -> tuple[str, ...]:
        if self.extremes is None:
            return ()
        low, high = self.extremes
        return (f"max {high:.1f}{self.unit[0]}", f"min {low:.1f}{self.unit[0]}")

    def _fit(self, width: float) -> tuple[int, float, float]:
        """Fit value, arrow and range side by side; fonts differ a lot in width.

        :param width: Room for all three in pixels.
        :type width: float
        :returns: Font size of the value, width of the value and width of the range.
        :rtype: tuple[int, float, float]
        """

        def text_width(text: str, size: int, bold: bool) -> int:
            font = QFont()
            font.setPixelSize(size)
            font.setBold(bold)
            return QFontMetrics(font).horizontalAdvance(text)

        range_width = max((text_width(line, self.RANGE_SIZE, False) for line in self._range_lines()), default=0)
        room = width - range_width - self.ARROW_WIDTH - 2 * self.GAP
        size = self.VALUE_SIZE
        while size > 20 and text_width(self._value_text(), size, True) > room:
            size -= 1
        return size, text_width(self._value_text(), size, True), range_width

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#1d1d1d"))
        painter.drawRoundedRect(QRectF(self.rect()), 10, 10)
        left = Qt.AlignLeft | Qt.AlignVCenter
        inner = QRectF(self.rect()).adjusted(14, 3, -14, -4)

        row = QRectF(inner.left(), inner.top(), inner.width(), self.VALUE_HEIGHT)
        size, value_width, _range_width = self._fit(inner.width())
        _draw_text(painter, row, self._value_text(), size, self.color, bold=True, align=left)
        if self.trend is not None:
            x = row.left() + value_width + self.GAP + self.ARROW_WIDTH / 2
            self._paint_trend(painter, QPointF(x, row.center().y() + 2))

        row = QRectF(inner.left(), row.bottom(), inner.width(), inner.bottom() - row.bottom())
        _draw_text(painter, row, self.caption, 16, MUTED_COLOR, align=left)
        if self.rating is not None:
            word, color = self.rating
            offset = painter.fontMetrics().horizontalAdvance(self.caption) + 12
            _draw_text(painter, row.adjusted(offset, 0, 0, 0), word, 17, color, bold=True, align=left)

        half = inner.height() / 2
        for index, line in enumerate(self._range_lines()):
            rect = QRectF(inner.left(), inner.top() + index * half, inner.width(), half)
            _draw_text(painter, rect, line, self.RANGE_SIZE, "#dddddd", align=Qt.AlignRight | Qt.AlignVCenter)

    def _paint_trend(self, painter: QPainter, center: QPointF) -> None:
        painter.save()
        painter.translate(center)
        painter.rotate(-45 * self.trend)
        painter.setPen(QPen(QColor(MUTED_COLOR if self.trend == 0 else "#ffffff"), 4, Qt.SolidLine, Qt.RoundCap))
        tip = QPointF(12, 0)
        painter.drawLine(QPointF(-12, 0), tip)
        painter.drawLine(tip, QPointF(4, -8))
        painter.drawLine(tip, QPointF(4, 8))
        painter.restore()


class ForecastPage(QWidget):
    """Full-screen page below the bar that all pages share: time, tabs, outdoor temperature and ✕.

    Taps are handled by :class:`MainWindow`, which asks :meth:`tab_at`.
    """

    MARGIN = 12
    HEADER_RATIO = 0.14
    FOOTER_RATIO = 0.07
    TIME_WIDTH = 108
    TAB_WIDTHS = {"climate": 66, "week": 86, "radar": 62, "radio": 60, "plex": 52, "lamp": 82, "calls": 70}
    CLOSE_WIDTH = 52
    TABS = (
        ("climate", "Climat"),
        ("week", "Semaine"),
        ("radar", "Radar"),
        ("radio", "Radio"),
        ("plex", "Plex"),
        ("lamp", "Lumière"),
        ("calls", "Appels"),
    )
    TAB = ""  # which of the tabs this page is

    def __init__(self, place: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.place = place
        self.tabs = self.TABS
        self.weather: Weather | None = None
        self._time_text = ""
        self._time_timer = QTimer(self, interval=1000, timeout=self._check_time)

    def showEvent(self, event):
        super().showEvent(event)
        self._time_timer.start()

    def hideEvent(self, event):
        self._time_timer.stop()
        super().hideEvent(event)

    def _check_time(self) -> None:
        if self._time_text != f"{datetime.now():%H:%M}":
            self.update()

    def set_weather(self, weather: Weather | None) -> None:
        self.weather = weather
        self.update()

    def _tab_rects(self) -> dict[str, QRectF]:
        header_h = self.height() * self.HEADER_RATIO
        left = self.MARGIN + self.TIME_WIDTH
        rects = {}
        for name, _label in self.tabs:
            rects[name] = QRectF(left, header_h * 0.1, self.TAB_WIDTHS[name], header_h * 0.8)
            left += self.TAB_WIDTHS[name]
        return rects

    def tab_at(self, global_pos: QPointF) -> str | None:
        """Return the name of the tab at a screen position, or None."""
        pos = QPointF(self.mapFromGlobal(global_pos.toPoint()))
        return next((name for name, rect in self._tab_rects().items() if rect.contains(pos)), None)

    def begin_press(self, global_pos: QPointF) -> bool:
        """Handle a press on the page itself; False returns to the clock."""
        return False

    def _paint_header(self, painter: QPainter) -> None:
        width, header_h = self.width(), self.height() * self.HEADER_RATIO
        tabs = self._tab_rects()
        for name, label in self.tabs:
            active = name == self.TAB
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#3a3a3a" if active else "#1d1d1d"))
            painter.drawRoundedRect(tabs[name].adjusted(2, 0, -2, 0), 10, 10)
            _draw_text(painter, tabs[name], label, header_h * 0.26, "#ffffff" if active else MUTED_COLOR, bold=active)
        self._time_text = f"{datetime.now():%H:%M}"
        time_rect = QRectF(self.MARGIN, 0, self.TIME_WIDTH, header_h)
        align = Qt.AlignLeft | Qt.AlignVCenter
        _draw_text(painter, time_rect, self._time_text, header_h * 0.48, "#ffffff", bold=True, align=align)
        # needs no code of its own: any press beside the tabs returns to the clock
        close = QRectF(width - self.MARGIN - self.CLOSE_WIDTH, header_h * 0.1, self.CLOSE_WIDTH, header_h * 0.8)
        _draw_close(painter, close)
        left = tabs[self.tabs[-1][0]].right() + 8
        self._paint_weather(painter, QRectF(left, 0, close.left() - left - 6, header_h))

    def _paint_weather(self, painter: QPainter, rect: QRectF) -> None:
        if self.weather is None:
            return
        size = rect.height() * 0.6
        icon = QRectF(rect.left(), (rect.height() - size) / 2, size, size)
        draw_weather_icon(painter, icon, icon_kind(self.weather.code), self.weather.is_day)
        temp = "–" if self.weather.temperature is None else f"{self.weather.temperature:.1f}°"
        now_rect = rect.adjusted(size + 6, 0, 0, 0)
        align = Qt.AlignLeft | Qt.AlignVCenter
        font = QFont()
        font.setBold(True)
        font.setPixelSize(int(rect.height() * 0.4))
        # a long value such as -12.3° gets a smaller font instead of being cut off
        scale = min(1.0, now_rect.width() * 0.97 / QFontMetrics(font).horizontalAdvance(temp))
        _draw_text(painter, now_rect, temp, rect.height() * 0.4 * scale, "#ffffff", bold=True, align=align)


class ClimatePage(ForecastPage):
    """Room temperature and humidity; :class:`MainWindow` adds the tiles, charts and buttons."""

    TAB = "climate"

    def __init__(self, place: str, parent: QWidget | None = None) -> None:
        super().__init__(place, parent)
        self.content = QVBoxLayout(self)
        self.content.setSpacing(4)

    def resizeEvent(self, event):
        self.content.setContentsMargins(0, round(self.height() * self.HEADER_RATIO) + 2, 0, 0)
        super().resizeEvent(event)

    def begin_press(self, global_pos: QPointF) -> bool:
        """Leave presses below the bar to the charts and buttons."""
        return self.mapFromGlobal(global_pos.toPoint()).y() >= self.height() * self.HEADER_RATIO

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self._paint_header(painter)


class WeekView(ForecastPage):
    """Seven-day forecast, opened by tapping the weather strip.

    One column per day; the temperature curve and the rain bars run through
    all of them, similar to the weekly overview of MeteoSwiss.
    """

    TAB = "week"
    # rows from the top of the columns: day, symbol, temperatures, curve, rain bars, three lines of text
    NAME_HEIGHT = 30
    ICON_HEIGHT = 62
    TEMPS_HEIGHT = 28
    LINE_HEIGHT = 21
    RAIN_HEIGHT = 48
    # hours per rain bar, and the amount in mm that at least fills the row
    BAR_HOURS = 3
    RAIN_FULL_MM = 4

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        width, height = self.width(), self.height()
        margin = self.MARGIN
        footer_h = height * self.FOOTER_RATIO
        self._paint_header(painter)
        if self.weather is None:
            _draw_text(painter, QRectF(0, 0, width, height), "Météo pas encore disponible", height * 0.05, MUTED_COLOR)
            return
        weather = self.weather
        days = weather.days_from(datetime.now().date(), WEEK_DAYS)
        top, bottom = height * self.HEADER_RATIO + 4, height - footer_h
        col_w = (width - 2 * margin) / max(1, len(days))
        for index, day in enumerate(days):
            column = QRectF(margin + index * col_w, top, col_w, bottom - top)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#1b1b1b" if index else "#282828"))
            painter.drawRoundedRect(column.adjusted(1.5, 0, -1.5, 0), 10, 10)
            self._paint_day(painter, column, day, is_today=day.day == datetime.now().date())

        if days:
            curve_top = top + self.NAME_HEIGHT + self.ICON_HEIGHT + self.TEMPS_HEIGHT
            rain_top = bottom - 3 * self.LINE_HEIGHT - 6 - self.RAIN_HEIGHT
            area = QRectF(margin, curve_top, len(days) * col_w, rain_top - curve_top)
            start = datetime.combine(days[0].day, datetime.min.time())
            self._paint_rain(painter, QRectF(margin, rain_top, area.width(), self.RAIN_HEIGHT), start, len(days))
            self._paint_curve(painter, area, start, len(days))
            now_x = area.left() + (datetime.now() - start).total_seconds() / 86400 * col_w
            if area.left() <= now_x <= area.right():
                painter.setPen(QPen(QColor("#bbbbbb"), 1, Qt.DashLine))
                painter.drawLine(QPointF(now_x, area.top() + 4), QPointF(now_x, rain_top + self.RAIN_HEIGHT))

        status = f"{self.place} · Open-Meteo · MeteoSwiss ICON-CH2 · mis à jour {weather.fetched:%H:%M}"
        if _is_stale(weather):
            status += " · hors ligne ?"
        _draw_text(painter, QRectF(margin, bottom, width - 2 * margin, footer_h), status, footer_h * 0.45, MUTED_COLOR)

    def _paint_day(self, painter: QPainter, column: QRectF, day: DayForecast, is_today: bool) -> None:
        name = "Auj." if is_today else f"{_day_name(day.day)} {day.day.day}"
        row = QRectF(column.left(), column.top(), column.width(), self.NAME_HEIGHT)
        _draw_text(painter, row, name, 19, "#ffffff", bold=True)
        row = QRectF(row.left(), row.bottom(), row.width(), self.ICON_HEIGHT)
        draw_weather_icon(painter, row, icon_kind(day.code))
        half = column.width() / 2
        row = QRectF(row.left(), row.bottom(), half - 4, self.TEMPS_HEIGHT)
        right, left = Qt.AlignRight | Qt.AlignVCenter, Qt.AlignLeft | Qt.AlignVCenter
        _draw_text(painter, row, _format_temp(day.t_max), 22, TEMP_COLOR, bold=True, align=right)
        _draw_text(painter, row.translated(half + 4, 0), _format_temp(day.t_min), 20, HUM_COLOR, align=left)

        prob = "" if day.precip_prob is None else f" {day.precip_prob}%"
        lines = (
            ("–" if day.precip_mm is None else f"{day.precip_mm:.0f} mm{prob}", HUM_COLOR),
            ("–" if day.sunshine_h is None else f"{day.sunshine_h:.0f} h soleil", SUN_COLOR),
            ("–" if day.gust_kmh is None else f"{day.gust_kmh:.0f} km/h", "#bbbbbb"),
        )
        row = QRectF(column.left(), column.bottom() - 3 * self.LINE_HEIGHT - 3, column.width(), self.LINE_HEIGHT)
        for text, color in lines:
            _draw_text(painter, row, text, 15, color)
            row.translate(0, self.LINE_HEIGHT)

    def _paint_curve(self, painter: QPainter, area: QRectF, start: datetime, days: int) -> None:
        points = [
            ((hour.time - start).total_seconds() / 86400 / days, hour.temperature)
            for hour in self.weather.hours
            if hour.temperature is not None and start <= hour.time <= start + timedelta(days=days)
        ]
        if len(points) < 2:
            return
        values = [value for _share, value in points]
        low, high, ticks = _nice_range(min(values), max(values), 8)
        inner = area.adjusted(0, 10, 0, -8)

        def y_of(value: float) -> float:
            return inner.bottom() - (value - low) / (high - low) * inner.height()

        for tick in range(ticks):
            value = low + tick * (high - low) / (ticks - 1)
            frost = value == 0 and low < 0
            painter.setPen(QPen(QColor(HUM_COLOR if frost else "#3a3a3a"), 1))
            painter.drawLine(QPointF(area.left(), y_of(value)), QPointF(area.right(), y_of(value)))
        line = QPainterPath()
        for index, (share, value) in enumerate(points):
            point = QPointF(area.left() + share * area.width(), y_of(value))
            if index:
                line.lineTo(point)
            else:
                line.moveTo(point)
        fill = QPainterPath(line)
        fill.lineTo(area.left() + points[-1][0] * area.width(), inner.bottom())
        fill.lineTo(area.left() + points[0][0] * area.width(), inner.bottom())
        gradient = QLinearGradient(0, inner.top(), 0, inner.bottom())
        color = QColor(TEMP_COLOR)
        for stop, alpha in ((0, 110), (1, 10)):
            color.setAlpha(alpha)
            gradient.setColorAt(stop, color)
        painter.fillPath(fill, gradient)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(TEMP_COLOR), 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPath(line)
        # the scale at the left, over the curve
        for value in (low, high):
            label = QRectF(area.left() + 5, y_of(value) - (0 if value == high else 16), 40, 16)
            _draw_text(painter, label, f"{value:.0f}°", 13, "#aaaaaa", align=Qt.AlignLeft | Qt.AlignVCenter)

    def _rain_bars(self, start: datetime, days: int) -> list[float]:
        """Return the precipitation of each ``BAR_HOURS`` hours from ``start``."""
        bars = [0.0] * (days * 24 // self.BAR_HOURS)
        for hour in self.weather.hours:
            # each value belongs to the hour before its time
            index = math.floor(((hour.time - start).total_seconds() / 3600 - 1) / self.BAR_HOURS)
            if 0 <= index < len(bars):
                bars[index] += hour.precip_mm
        return bars

    def _paint_rain(self, painter: QPainter, area: QRectF, start: datetime, days: int) -> None:
        bars = self._rain_bars(start, days)
        full = max(self.RAIN_FULL_MM, *bars)
        width = area.width() / len(bars)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(HUM_COLOR))
        for index, amount in enumerate(bars):
            if amount >= 0.1:
                height = max(2.0, amount / full * (area.height() - 4))
                painter.drawRect(QRectF(area.left() + index * width + 1, area.bottom() - height, width - 2, height))
        painter.setPen(QPen(QColor("#3a3a3a"), 1))
        painter.drawLine(area.bottomLeft(), area.bottomRight())


class RadarView(ForecastPage):
    """Animated precipitation radar of the last two hours, to zoom and drag.

    :class:`MainWindow` reports each new press with :meth:`begin_press`; this
    way the press that opened the page does not count as a tap on it.
    """

    TAB = "radar"
    RADAR_OPACITY = 0.7
    ZOOMS = (1, 2, 4)  # screen pixels per region pixel
    # Where the place sits in the initial view, as a share of width and height:
    # weather mostly comes from the south-west, so most of the room is there.
    HOME_AT = (0.65, 0.45)
    BUTTON_SIZE = 52
    DRAG_PX = 12

    tapped = Signal()

    def __init__(self, place: str, latitude: float, longitude: float, parent: QWidget | None = None) -> None:
        super().__init__(place, parent)
        # all positions are pixels of the radar region
        origin_x, origin_y = region_origin(latitude, longitude)
        self._home = QPointF(-REGION_LEFT, -REGION_TOP)
        self._towns = []
        for name, zoom, lat, lon in RADAR_TOWNS:
            x, y = map_position(lat, lon)
            self._towns.append((name, zoom, QPointF(x - origin_x, y - origin_y)))
        self.radar: Radar | None = None
        self.error = ""
        self._images: list[QImage] = []
        self._maps: dict[int, QPixmap] = {}
        self._index = 0
        self._zoom = self.ZOOMS[0]
        self._corner = QPointF()  # top left of the visible part
        self._press_pos: QPointF | None = None
        self._press_corner = QPointF()
        self._dragging = False
        self._frame_timer = QTimer(self, singleShot=True, timeout=self._next_frame)

    # -- Data -----------------------------------------------------------------
    def set_radar(self, radar: Radar) -> None:
        """Show new radar images, starting with the latest one."""
        self.radar, self.error = radar, ""
        colors = [0, *(QColor(color).rgba() for _limit, color in RATE_COLORS)]
        self._images = []
        for frame in radar.frames:
            # the image only refers to the bytes, which `radar` keeps alive
            image = QImage(frame.classes, REGION_WIDTH, REGION_HEIGHT, REGION_WIDTH, QImage.Format_Indexed8)
            image.setColorTable(colors)
            self._images.append(image)
        self._show_frame(len(self._images) - 1)

    def set_error(self) -> None:
        """Say that the radar is unavailable unless older images can still be shown."""
        self.error = "Radar indisponible"
        self.update()

    def set_map(self, scale: int, picture: QImage) -> None:
        """Use ``picture`` of the whole region, ``scale`` pixels per region pixel, as the map."""
        self._maps[scale] = QPixmap.fromImage(picture)
        self.update()

    def missing_map(self) -> int | None:
        """Return the scale of the next map to load, or None."""
        return next((scale for scale in MAP_SCALES if scale not in self._maps), None)

    # -- Animation ------------------------------------------------------------
    def _show_frame(self, index: int) -> None:
        self._index = index
        self.update()
        if self.isVisible() and self._images:
            last = index == len(self._images) - 1
            self._frame_timer.start(RADAR_LAST_FRAME_MS if last else RADAR_FRAME_MS)

    def _next_frame(self) -> None:
        if self._images:
            self._show_frame((self._index + 1) % len(self._images))

    def showEvent(self, event):
        super().showEvent(event)
        self._show_frame(max(0, len(self._images) - 1))

    def hideEvent(self, event):
        self._frame_timer.stop()
        self._press_pos = None
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reset_view()

    # -- Zoom and drag --------------------------------------------------------
    def _map_rect(self) -> QRectF:
        top = round(self.height() * self.HEADER_RATIO) + 4
        return QRectF(0, top, self.width(), round(self.height() * (1 - self.FOOTER_RATIO)) - top)

    def _home_corner(self) -> QPointF:
        area = self._map_rect()
        share_x, share_y = self.HOME_AT
        return self._home - QPointF(area.width() * share_x, area.height() * share_y) / self.ZOOMS[0]

    def _move_to(self, corner: QPointF) -> None:
        """Move the visible part, keeping it inside the region and on whole screen pixels."""
        area = self._map_rect()

        def limit(value: float, visible: float, total: int) -> float:
            value = max(0.0, min(value, total - visible)) if visible < total else (total - visible) / 2
            return round(value * self._zoom) / self._zoom

        self._corner = QPointF(
            limit(corner.x(), area.width() / self._zoom, REGION_WIDTH),
            limit(corner.y(), area.height() / self._zoom, REGION_HEIGHT),
        )
        self.update()

    def _to_screen(self, pos: QPointF) -> QPointF:
        return self._map_rect().topLeft() + (pos - self._corner) * self._zoom

    def is_initial_view(self) -> bool:
        return self._zoom == self.ZOOMS[0] and (self._corner - self._home_corner()).manhattanLength() < 2

    def reset_view(self) -> None:
        """Go back to the initial zoom and position."""
        self._zoom = self.ZOOMS[0]
        self._move_to(self._home_corner())

    def zoom_by(self, steps: int) -> None:
        """Zoom in or out around the place, or around the centre while the place is out of view."""
        index = self.ZOOMS.index(self._zoom) + steps
        if not 0 <= index < len(self.ZOOMS):
            return
        area = self._map_rect()
        anchor = self._to_screen(self._home)
        if not area.contains(anchor):
            anchor = area.center()
        offset = anchor - area.topLeft()
        fixed = self._corner + offset / self._zoom
        self._zoom = self.ZOOMS[index]
        self._move_to(fixed - offset / self._zoom)

    def _buttons(self) -> dict[str, QRectF]:
        """Return the buttons that do something in the current view."""
        area, size = self._map_rect(), self.BUTTON_SIZE
        rects = {
            name: QRectF(area.right() - size - 10, area.top() + 10 + index * (size + 10), size, size)
            for index, name in enumerate(("in", "out", "home"))
        }
        if self._zoom == self.ZOOMS[-1]:
            del rects["in"]
        if self._zoom == self.ZOOMS[0]:
            del rects["out"]
        if self.is_initial_view():
            del rects["home"]
        return rects

    def begin_press(self, global_pos: QPointF) -> bool:
        """Start a tap or drag, or use the button at a screen position.

        :param global_pos: Screen position of the press.
        :type global_pos: QPointF
        :returns: False when the press is not on the map.
        :rtype: bool
        """
        pos = QPointF(self.mapFromGlobal(global_pos.toPoint()))
        if not self._map_rect().contains(pos):
            return False
        for name, rect in self._buttons().items():
            if rect.adjusted(-5, -5, 5, 5).contains(pos):
                {"in": lambda: self.zoom_by(1), "out": lambda: self.zoom_by(-1), "home": self.reset_view}[name]()
                return True
        self._press_pos, self._press_corner, self._dragging = pos, self._corner, False
        return True

    def mousePressEvent(self, event):
        # accepted, so that the moves and the release come here too
        event.accept()

    def mouseMoveEvent(self, event):
        if self._press_pos is None:
            return
        moved = event.position() - self._press_pos
        if self._dragging or moved.manhattanLength() > self.DRAG_PX:
            self._dragging = True
            self._move_to(self._press_corner - moved / self._zoom)

    def mouseReleaseEvent(self, event):
        was_tap = self._press_pos is not None and not self._dragging
        self._press_pos = None
        if was_tap:
            self.tapped.emit()

    # -- Painting -------------------------------------------------------------
    def _paint_buttons(self, painter: QPainter) -> None:
        for name, rect in self._buttons().items():
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 170))
            painter.drawRoundedRect(rect, 10, 10)
            center, size = rect.center(), rect.width() * 0.22
            painter.setPen(QPen(QColor("#ffffff"), 4, Qt.SolidLine, Qt.RoundCap))
            if name == "home":
                painter.setPen(QPen(QColor("#ffffff"), 3))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(center, size, size)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(TEMP_COLOR))
                painter.drawEllipse(center, size * 0.4, size * 0.4)
                continue
            painter.drawLine(center - QPointF(size, 0), center + QPointF(size, 0))
            if name == "in":
                painter.drawLine(center - QPointF(0, size), center + QPointF(0, size))

    def _paint_legend(self, painter: QPainter, area: QRectF) -> None:
        cell_w, cell_h = 27, 9
        box = QRectF(0, 0, len(RATE_COLORS) * cell_w + 52, 32)
        box.moveBottomRight(area.bottomRight() - QPointF(8, 12))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 170))
        painter.drawRoundedRect(box, 8, 8)
        for index, (limit, color) in enumerate(RATE_COLORS):
            cell = QRectF(box.left() + 8 + index * cell_w, box.top() + 5, cell_w, cell_h)
            painter.fillRect(cell, QColor(color))
            _draw_text(painter, cell.translated(0, 11).adjusted(0, 0, 0, 3), f"{limit:g}", 11, "#dddddd")
        unit = QRectF(box.right() - 42, box.top(), 40, box.height())
        _draw_text(painter, unit, "mm/h", 11, "#dddddd")

    def _paint_place(self, painter: QPainter, pos: QPointF, name: str, home: bool = False) -> None:
        size = 17 if home else 14
        painter.setPen(QPen(QColor("#000000"), 1.5))
        painter.setBrush(QColor(TEMP_COLOR if home else "#ffffff"))
        painter.drawEllipse(pos, size * 0.35, size * 0.35)
        rect = QRectF(pos.x() + size * 0.6, pos.y() - size, 160, 2 * size)
        align = Qt.AlignLeft | Qt.AlignVCenter
        _draw_text(painter, rect.translated(1, 1), name, size, "#000000", home, align)
        _draw_text(painter, rect, name, size, "#ffffff", home, align)

    def _paint_map(self, painter: QPainter, area: QRectF) -> None:
        visible = QRectF(self._corner, area.size() / self._zoom)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, self._zoom > 1)
        # the finest map that is not finer than the screen
        scale = max((scale for scale in self._maps if scale <= self._zoom), default=None)
        if scale is not None:
            source = QRectF(visible.topLeft() * scale, visible.size() * scale)
            painter.drawPixmap(area, self._maps[scale], source)
        if self._images:
            painter.setOpacity(self.RADAR_OPACITY)
            painter.drawImage(area, self._images[self._index], visible)
            painter.setOpacity(1)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self._paint_header(painter)
        area = self._map_rect()
        painter.save()
        painter.setClipRect(area)
        self._paint_map(painter, area)
        for name, zoom, town in self._towns:
            pos = self._to_screen(town)
            # leave out names that the edge would cut off
            if zoom <= self._zoom and area.adjusted(0, 12, -70, -12).contains(pos):
                self._paint_place(painter, pos, name)
        self._paint_place(painter, self._to_screen(self._home), self.place, home=True)
        self._paint_buttons(painter)
        if self._images:
            self._paint_legend(painter, area)
            badge = QRectF(area.left() + 10, area.top() + 10, 92, 40)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 170))
            painter.drawRoundedRect(badge, 8, 8)
            _draw_text(painter, badge, f"{self.radar.frames[self._index].time:%H:%M}", 26, "#ffffff", bold=True)
            progress = (self._index + 1) / len(self._images)
            painter.fillRect(QRectF(area.left(), area.bottom() - 4, area.width() * progress, 4), QColor(HUM_COLOR))
        painter.restore()

        status = self.error or "Chargement du radar …"
        if self._images:
            latest = self.radar.frames[-1].time
            status = f"Radar : MétéoSuisse · Carte : swisstopo · dernière image {latest:%H:%M}"
            if (datetime.now() - latest).total_seconds() > RADAR_STALE_S:
                status += " · hors ligne ?"
        footer = QRectF(self.MARGIN, area.bottom(), self.width() - 2 * self.MARGIN, self.height() - area.bottom())
        _draw_text(painter, footer, status, footer.height() * 0.45, MUTED_COLOR if self._images else "#ffffff")


class PlexLoader(QObject):
    """Run the blocking Plex calls in background threads."""

    loaded = Signal(str, object)  # category or key of a genre, list of collections
    failed = Signal(str)
    code_ready = Signal(int, str)
    code_checked = Signal(int, bool)
    code_expired = Signal()
    unlinked = Signal()
    cover_ready = Signal(object, QImage)  # collection or track, cover

    COVER_THREADS = 3

    def __init__(self, plex: Plex, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.plex = plex
        self._busy: set[str] = set()
        # the covers asked for last are the ones on the screen now
        self._covers: queue.LifoQueue[tuple[Collection | Track, int]] = queue.LifoQueue()
        self._cover_threads: list[threading.Thread] = []

    def _start(self, name: str, work) -> None:
        if name in self._busy:
            return
        self._busy.add(name)

        def run() -> None:
            try:
                emit = work()
            except NotLinkedError:
                emit = self.unlinked.emit
            except Exception as exc:
                # Thread boundary: see SensorReader._run.
                message = str(exc) or type(exc).__name__

                def emit() -> None:
                    self.failed.emit(message)

            self._busy.discard(name)
            emit()

        threading.Thread(target=run, daemon=True).start()

    def load(self, category: str) -> None:
        """Load "playlists", "genres", "recent" or "albums"."""

        def work():
            items = getattr(self.plex, category)()
            return lambda: self.loaded.emit(category, items)

        self._start(category, work)

    def load_genre(self, genre: Collection) -> None:
        """Load the albums of a genre."""

        def work():
            items = self.plex.genre_albums(genre)
            return lambda: self.loaded.emit(genre.key, items)

        self._start(genre.key, work)

    def request_code(self) -> None:
        def work():
            pin, code = self.plex.request_code()
            return lambda: self.code_ready.emit(pin, code)

        self._start("code", work)

    def check_code(self, pin: int) -> None:
        def work():
            try:
                done = self.plex.check_code(pin)
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                return self.code_expired.emit
            return lambda: self.code_checked.emit(pin, done)

        self._start("check", work)

    def load_cover(self, item: Collection | Track, size: int) -> None:
        self._covers.put((item, size))
        if len(self._cover_threads) < self.COVER_THREADS:
            thread = threading.Thread(target=self._cover_loop, daemon=True)
            self._cover_threads.append(thread)
            thread.start()

    def _cover_loop(self) -> None:
        while True:
            item, size = self._covers.get()
            try:
                image = QImage.fromData(self.plex.cover(item, size))
            except Exception:
                # a missing cover is drawn as a note
                image = QImage()
            self.cover_ready.emit(item, image)


class PlexView(QWidget):
    """Playlists, genres and albums of the Plex server as covers to scroll and tap."""

    CATEGORIES = (("playlists", "Playlists"), ("genres", "Genres"), ("recent", "Récents"), ("albums", "Albums"))
    SIDE_WIDTH = 116
    # the line above the albums of a genre, and its two buttons
    HEAD_HEIGHT = 54
    BACK_WIDTH = 76
    SHUFFLE_WIDTH = 190
    RAIL_WIDTH = 40
    COLUMNS = 4
    GAP = 10
    CAPTION = 40
    DRAG_PX = 12
    SCROLL_MS = 30
    CODE_CHECK_MS = 3000
    RELOAD_S = 15 * 60
    MAX_COVERS = 120

    def __init__(self, loader: PlexLoader, player: Player, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.loader, self.player = loader, player
        self.category = "playlists"
        self.genre: Collection | None = None  # whose albums are shown
        self.message = ""
        self.code = ""
        self._pin = 0
        self._items: dict[str, list[Collection]] = {}
        self._loaded_at: dict[str, datetime] = {}
        self._covers: OrderedDict[Collection, QPixmap | None] = OrderedDict()
        self._scroll = 0.0
        self._speed = 0.0
        self._press: QPointF | None = None
        self._last_y = 0.0
        self._mode = ""  # what the finger does: "tap", "drag" or "rail"
        self._rail_letter = ""
        self._scroll_timer = QTimer(self, interval=self.SCROLL_MS, timeout=self._glide)
        self._code_timer = QTimer(self, interval=self.CODE_CHECK_MS, timeout=self._check_code)
        loader.loaded.connect(self._on_loaded)
        loader.failed.connect(self._on_failed)
        loader.unlinked.connect(self._on_unlinked)
        loader.code_ready.connect(self._on_code)
        loader.code_checked.connect(self._on_code_checked)
        loader.code_expired.connect(self._on_code_expired)
        loader.cover_ready.connect(self._on_cover)
        player.changed.connect(self.update)

    # -- Data -----------------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        self._load()

    def hideEvent(self, event):
        self._scroll_timer.stop()
        self._press = None
        super().hideEvent(event)

    def _load(self) -> None:
        """Load the category or genre if it is missing or old; without a link, get a code first."""
        if not self.loader.plex.linked:
            if not self.code:
                self.loader.request_code()
            return
        if self.genre is not None:
            self.loader.load_genre(self.genre)
            return
        loaded = self._loaded_at.get(self.category)
        # the few playlists and genres load quickly, and a new one should show up at once
        quick = self.category in ("playlists", "genres")
        if loaded is None or quick or (datetime.now() - loaded).total_seconds() > self.RELOAD_S:
            self.loader.load(self.category)

    def show_category(self, category: str, genre: Collection | None = None) -> None:
        """Show a category, or the albums of one of the genres."""
        if (category, genre) != (self.category, self.genre):
            self.category, self.genre, self._scroll, self._speed = category, genre, 0.0, 0.0
        self.message = ""
        self._load()
        self.update()

    def _on_loaded(self, category: str, items: list[Collection]) -> None:
        self._items[category], self._loaded_at[category] = items, datetime.now()
        self.message = ""
        self._scroll_to(self._scroll)

    def _on_failed(self, message: str) -> None:
        print(f"Plex: {message}", file=sys.stderr)
        self.message = "Plex ne répond pas"
        self.update()

    def _on_unlinked(self) -> None:
        if self.isVisible():
            self._load()

    def _on_code(self, pin: int, code: str) -> None:
        self._pin, self.code, self.message = pin, code, ""
        # goes on behind the clock, as entering the code takes a while
        self._code_timer.start()
        self.update()

    def _check_code(self) -> None:
        self.loader.check_code(self._pin)

    def _on_code_checked(self, pin: int, done: bool) -> None:
        if done and pin == self._pin:
            self._forget_code()

    def _on_code_expired(self) -> None:
        self._forget_code()

    def _forget_code(self) -> None:
        self._code_timer.stop()
        self.code = ""
        if self.isVisible():
            self._load()
        self.update()

    def _on_cover(self, collection: Collection | Track, image: QImage) -> None:
        if isinstance(collection, Track):
            return  # for the music page
        if not image.isNull():
            side = int(self._cell_width())
            image = image.scaled(side, side, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        self._covers[collection] = None if image.isNull() else QPixmap.fromImage(image)
        while len(self._covers) > self.MAX_COVERS:
            self._covers.popitem(last=False)
        self.update()

    def _cover(self, collection: Collection) -> QPixmap | None:
        if collection in self._covers:
            self._covers.move_to_end(collection)
            return self._covers[collection]
        self._covers[collection] = None
        self.loader.load_cover(collection, int(self._cell_width()))
        return None

    # -- Layout ---------------------------------------------------------------
    @property
    def _shown(self) -> str:
        """Name of the list on the screen: the key of the open genre, or the category."""
        return self.genre.key if self.genre is not None else self.category

    def items(self) -> list[Collection]:
        return self._items.get(self._shown, [])

    def _category_rects(self) -> dict[str, QRectF]:
        height = (self.height() + self.GAP) / len(self.CATEGORIES)
        return {
            name: QRectF(0, index * height, self.SIDE_WIDTH, height - self.GAP)
            for index, (name, _label) in enumerate(self.CATEGORIES)
        }

    def _grid_rect(self) -> QRectF:
        left = self.SIDE_WIDTH + self.GAP
        top = self.HEAD_HEIGHT + self.GAP if self.genre is not None else 0
        rail = self.RAIL_WIDTH if self._has_rail() else 0
        return QRectF(left, top, self.width() - left - rail, self.height() - top)

    def _has_rail(self) -> bool:
        return self.category == "albums" or self.genre is not None

    def _rail_rect(self) -> QRectF:
        grid = self._grid_rect()
        return QRectF(self.width() - self.RAIL_WIDTH, grid.top(), self.RAIL_WIDTH, grid.height())

    def _head_rects(self) -> dict[str, QRectF]:
        """Return the buttons above the albums of a genre."""
        if self.genre is None:
            return {}
        left = self.SIDE_WIDTH + self.GAP
        return {
            "back": QRectF(left, 0, self.BACK_WIDTH, self.HEAD_HEIGHT),
            "shuffle": QRectF(self.width() - self.SHUFFLE_WIDTH, 0, self.SHUFFLE_WIDTH, self.HEAD_HEIGHT),
        }

    def _cell_width(self) -> float:
        # always leaves room for the rail, so covers have one size in all categories
        room = self.width() - self.SIDE_WIDTH - self.GAP - self.RAIL_WIDTH
        return (room - (self.COLUMNS - 1) * self.GAP) / self.COLUMNS

    def _row_height(self) -> float:
        return self._cell_width() + self.CAPTION + self.GAP

    def _cell_rect(self, index: int) -> QRectF:
        row, column = divmod(index, self.COLUMNS)
        grid, side = self._grid_rect(), self._cell_width()
        top = grid.top() + row * self._row_height() - self._scroll
        return QRectF(grid.left() + column * (side + self.GAP), top, side, side + self.CAPTION)

    def item_at(self, pos: QPointF) -> Collection | None:
        if not self._grid_rect().contains(pos):
            return None
        first = int(self._scroll // self._row_height()) * self.COLUMNS
        for index in range(first, min(len(self.items()), first + 4 * self.COLUMNS)):
            if self._cell_rect(index).contains(pos):
                return self.items()[index]
        return None

    # -- Scrolling ------------------------------------------------------------
    def _max_scroll(self) -> float:
        rows = math.ceil(len(self.items()) / self.COLUMNS)
        return max(0.0, rows * self._row_height() - self.GAP - self._grid_rect().height())

    def _scroll_to(self, value: float) -> None:
        self._scroll = max(0.0, min(value, self._max_scroll()))
        self.update()

    def _glide(self) -> None:
        self._speed *= 0.93
        before = self._scroll
        self._scroll_to(self._scroll + self._speed)
        if abs(self._speed) < 1 or self._scroll == before:
            self._scroll_timer.stop()

    def _jump_to_letter(self, y: float) -> None:
        letters = sorted({item.letter for item in self.items()})  # "#" sorts before "A"
        if not letters:
            return
        rail = self._rail_rect()
        part = (y - rail.top()) / rail.height()
        self._rail_letter = letters[max(0, min(len(letters) - 1, int(part * len(letters))))]
        index = next(i for i, item in enumerate(self.items()) if item.letter == self._rail_letter)
        self._scroll_to(index // self.COLUMNS * self._row_height())

    def mousePressEvent(self, event):
        event.accept()
        pos = event.position()
        gliding = self._scroll_timer.isActive()
        self._scroll_timer.stop()
        self._press, self._last_y, self._speed = pos, pos.y(), 0.0
        # a touch that stops the scrolling does not choose anything
        self._mode = "drag" if gliding else "tap"
        if self._has_rail() and self._rail_rect().contains(pos):
            self._mode = "rail"
            self._jump_to_letter(pos.y())

    def mouseMoveEvent(self, event):
        if self._press is None:
            return
        pos = event.position()
        if self._mode == "rail":
            self._jump_to_letter(pos.y())
            return
        if self._mode == "tap" and (pos - self._press).manhattanLength() > self.DRAG_PX:
            self._mode = "drag"
        if self._mode == "drag":
            step = self._last_y - pos.y()
            self._last_y = pos.y()
            self._speed = 0.5 * self._speed + 0.5 * step
            self._scroll_to(self._scroll + step)

    def mouseReleaseEvent(self, event):
        mode, press = self._mode, self._press
        self._press, self._mode, self._rail_letter = None, "", ""
        self.update()
        if press is None:
            return
        if mode == "drag":
            self._scroll_timer.start()
        elif mode == "tap":
            self._tap(press)

    def _tap(self, pos: QPointF) -> None:
        category = next((name for name, rect in self._category_rects().items() if rect.contains(pos)), None)
        button = next((name for name, rect in self._head_rects().items() if rect.contains(pos)), None)
        if category is not None:
            self.show_category(category)
        elif button == "back":
            self.show_category("genres")
        elif self.message:
            self.show_category(self.category, self.genre)
        elif (item := self.genre if button == "shuffle" else self.item_at(pos)) is None:
            return
        elif item.kind == "genre" and button is None:
            self.show_category("genres", item)
        elif item != self.player.source:
            self.player.play(item, lambda: self.loader.plex.tracks(item))

    # -- Painting -------------------------------------------------------------
    def _paint_code(self, painter: QPainter) -> None:
        rect = QRectF(self.rect())
        third = rect.height() / 4
        top = QRectF(0, 0, rect.width(), third)
        _draw_text(painter, top, "Sur un téléphone ou un ordinateur, ouvrir", 22, "#bbbbbb")
        _draw_text(painter, top.translated(0, third * 0.75), "plex.tv/link", 34, "#e5a00d", bold=True)
        _draw_text(painter, top.translated(0, third * 1.5), "et entrer ce code :", 22, "#bbbbbb")
        code = self.code or "…"
        _draw_text(painter, QRectF(0, third * 2.3, rect.width(), third * 1.6), code, 84, "#ffffff", bold=True)

    def _paint_cell(self, painter: QPainter, rect: QRectF, item: Collection) -> None:
        cover = QRectF(rect.left(), rect.top(), rect.width(), rect.width())
        if (picture := self._cover(item)) is not None:
            painter.drawPixmap(cover.topLeft().toPoint(), picture, QRectF(0, 0, cover.width(), cover.height()).toRect())
        else:
            painter.fillRect(cover, QColor("#262626"))
            _draw_note(painter, cover.center(), 44, "#666666")
        active = item == self.player.source
        if active:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(MUSIC_COLOR), 5))
            painter.drawRect(cover.adjusted(2, 2, -3, -3))
        name = QRectF(rect.left(), cover.bottom() + 2, rect.width(), 20)
        _draw_line(painter, name, item.name, 15, MUSIC_COLOR if active else "#ffffff", bold=True)
        detail = f"{item.size} album{'s' if item.size > 1 else ''}" if item.kind == "genre" else item.artist
        _draw_line(painter, name.translated(0, 18), detail, 13, MUTED_COLOR)

    def _paint_head(self, painter: QPainter, genre: Collection) -> None:
        """Draw the name of the open genre between the buttons to go back and to play all of it."""
        rects = self._head_rects()
        active = genre == self.player.source
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#333333"))
        for rect in rects.values():
            painter.drawRoundedRect(rect, 10, 10)
        center = rects["back"].center()
        painter.setPen(QPen(QColor("#ffffff"), 4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        painter.drawPolyline([center + QPointF(5, -11), center + QPointF(-6, 0), center + QPointF(5, 11)])
        _draw_text(painter, rects["shuffle"], "Tout mélanger", 20, MUSIC_COLOR if active else "#ffffff", bold=True)
        left = rects["back"].right() + 14
        name = QRectF(left, 0, rects["shuffle"].left() - 14 - left, self.HEAD_HEIGHT)
        _draw_line(painter, name, genre.name, 22, "#ffffff", bold=True)

    def _paint_rail(self, painter: QPainter) -> None:
        letters = sorted({item.letter for item in self.items()})
        rail = self._rail_rect()
        if not letters:
            return
        step = rail.height() / len(letters)
        for index, letter in enumerate(letters):
            rect = QRectF(rail.left(), rail.top() + index * step, rail.width(), step)
            active = letter == self._rail_letter
            _draw_text(painter, rect, letter, min(14, step), "#ffffff" if active else "#aaaaaa", bold=True)
        if self._rail_letter:
            bubble = QRectF(0, 0, 100, 100)
            bubble.moveCenter(self._grid_rect().center())
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 200))
            painter.drawRoundedRect(bubble, 16, 16)
            _draw_text(painter, bubble, self._rail_letter, 64, "#ffffff", bold=True)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        if not self.loader.plex.linked and not self.message:
            self._paint_code(painter)
            return
        rects = self._category_rects()
        for name, label in self.CATEGORIES:
            active = name == self.category
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#3a3a3a" if active else "#1d1d1d"))
            painter.drawRoundedRect(rects[name], 10, 10)
            _draw_text(painter, rects[name], label, 19, "#ffffff" if active else MUTED_COLOR, bold=active)
        if self.genre is not None:
            self._paint_head(painter, self.genre)
        grid = self._grid_rect()
        if self.message or not self.items():
            loaded = self._shown in self._items
            text = self.message or ("Rien à afficher" if loaded else "Chargement …")
            _draw_text(painter, grid, text, 22, MUTED_COLOR)
            return
        painter.save()
        painter.setClipRect(grid)
        first = int(self._scroll // self._row_height()) * self.COLUMNS
        for index in range(first, len(self.items())):
            rect = self._cell_rect(index)
            if rect.top() > self.height():
                break
            self._paint_cell(painter, rect, self.items()[index])
        painter.restore()
        if self._has_rail():
            self._paint_rail(painter)


class OnAirLoader(QObject):
    """Look up in the background what a station plays right now."""

    finished = Signal(object, object, object)  # the request, OnAir or None, picture or None

    def start(self, request: tuple[Station, str, int]) -> None:
        threading.Thread(target=self._run, args=(request,), daemon=True).start()

    def _run(self, request: tuple[Station, str, int]) -> None:
        station, title, _turn = request
        onair = picture = None
        try:
            onair = fetch_onair(station.onair, title)
            if onair is not None and onair.image:
                picture = QImage.fromData(onair.image)
        except Exception as exc:
            # Thread boundary: see SensorReader._run. The logo stays instead.
            print(f"No picture for {station.name}: {exc}", file=sys.stderr)
        if picture is not None and picture.isNull():
            picture = None
        self.finished.emit(request, onair, picture)


class CoverView(QWidget):
    """Large cover of the current track, or logo of the station; a tap closes it."""

    def __init__(self, player: Player, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.player = player
        self.cover: QImage | None = None
        self.title = ""  # what the station plays
        self.hide()

    def mousePressEvent(self, event):
        # accepted, so that the release comes here and nothing below is tapped
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()
        self.hide()

    def paintEvent(self, _event) -> None:
        player = self.player
        if player.source is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.fillRect(self.rect(), QColor(BG_COLOR))
        side = self.height()
        _draw_cover(painter, QRectF(0, 0, side, side), self.cover)
        left = side + 24
        if (track := player.track) is not None:
            number = f"{player.position + 1} / {len(player.tracks)}"
            texts = (track.title, track.artist, track.album, number)
        else:
            # most stations send "artist - title"
            texts = (player.source.name, *(split_title(self.title) or (self.title,)))
        styles = ((30, "#ffffff", True), (24, "#dddddd", False), (20, "#bbbbbb", False), (18, MUTED_COLOR, False))
        lines = [(text, *style) for text, style in zip(texts, styles, strict=False)]
        top = side / 2 - 21 * len(lines)
        for text, size, color, bold in lines:
            _draw_line(painter, QRectF(left, top, self.width() - left, 42), text, size, color, bold=bold)
            top += 42


class MusicView(ForecastPage):
    """Radio stations or the Plex library, what is playing, and the volume."""

    picture_changed = Signal()

    COLUMNS = 4
    GAP = 10
    BAR_HEIGHT = 116
    BUTTON_SIZE = 72
    # height of the area that takes a finger, and width of the percentage beside it
    SLIDER_HEIGHT = 56
    PERCENT_WIDTH = 104
    KNOB_RADIUS = 14
    # side of the cover in the bar, and of the picture loaded for it and the large view
    COVER_SIDE = 96
    COVER_PIXELS = 300
    # Seconds between two looks at stations whose stream does not name each song or show.
    ONAIR_POLL_S = 20
    SHOW_POLL_S = 300

    def __init__(self, place: str, player: Player, plex: Plex | None = None, parent: QWidget | None = None) -> None:
        super().__init__(place, parent)
        self.mode = "radio"
        self.plex_view = PlexView(PlexLoader(plex, self), player, self) if plex is not None else None
        if self.plex_view is not None:
            self.plex_view.hide()
            self.plex_view.loader.cover_ready.connect(self._on_cover)
        self.cover_view = CoverView(player, self)
        self._cover_thumb = ""
        self.player = player
        self._sliding = False
        self._logos: dict[Station, QPixmap] = {}
        self._station_covers: dict[Station, QImage] = {}
        self._onair_enabled = _env_flag("PI_TEMP_ONAIR", "1")
        self._onair_request: tuple[Station, str, int] | None = None
        self._onair_text = ""
        self._onair_picture: QImage | None = None
        self._onair_loader = OnAirLoader(self)
        self._onair_loader.finished.connect(self._on_onair)
        # also shows the picture; set by the main window
        self.clock_button: QWidget | None = None
        self._onair_timer = QTimer(self, interval=5000, timeout=self._check_onair)
        self._logo_fetcher = LogoFetcher(self)
        self._logo_fetcher.finished.connect(self._on_logos)
        player.changed.connect(self._on_player)

    def _on_player(self) -> None:
        """Follow the player; each new album cover is loaded once."""
        source, track = self.player.source, self.player.track
        if source is None:
            self.cover_view.hide()
        thumb = track.thumb if track is not None else ""
        if isinstance(source, Station):
            self._check_onair()
            picture = self._onair_picture
            self.cover_view.cover = picture if picture is not None else self._station_covers.get(source)
            self.cover_view.title = self._onair_text or self.player.title
        elif track is None or thumb != self._cover_thumb:
            self.cover_view.cover = None
            if thumb and self.plex_view is not None:
                self.plex_view.loader.load_cover(track, self.COVER_PIXELS)
        self._cover_thumb = thumb
        if isinstance(source, Station) != self._onair_timer.isActive():
            if isinstance(source, Station):
                self._onair_timer.start()
            else:
                self._onair_timer.stop()
        self.cover_view.update()
        self.update()
        self.picture_changed.emit()

    def _check_onair(self) -> None:
        """Ask for the picture of a new song or show, but only while it can be seen."""
        station, title = self.player.source, self.player.title
        if not isinstance(station, Station):
            self._onair_request = None
            return
        if self._onair_request is None or self._onair_request[:2] != (station, title):
            self._onair_request, self._onair_text, self._onair_picture = (station, title, -1), "", None
        seen = self.isVisible() or (self.clock_button is not None and self.clock_button.isVisible())
        if not (self._onair_enabled and seen and self.player.playing):
            return
        turn = 0
        if station.onair.startswith("fluxfm:"):
            turn = int(time.monotonic() // self.ONAIR_POLL_S)
        elif split_title(title) is None:
            if not station.onair:
                return
            turn = int(time.monotonic() // self.SHOW_POLL_S)
        if turn != self._onair_request[2]:
            self._onair_request = (station, title, turn)
            self._onair_loader.start(self._onair_request)

    def _on_onair(self, request: tuple[Station, str, int], onair: OnAir | None, picture: QImage | None) -> None:
        # a late answer for an earlier song is dropped
        if request == self._onair_request:
            self._onair_text = onair.text if onair is not None else ""
            self._onair_picture = picture
            self._on_player()

    def _on_cover(self, item: Collection | Track, image: QImage) -> None:
        # a late answer for an earlier track is dropped
        if isinstance(item, Track) and item.thumb == self._cover_thumb and not image.isNull():
            self.cover_view.cover = image
            self.cover_view.update()
            self.update()
            self.picture_changed.emit()

    def _cover_rect(self) -> QRectF | None:
        """Return the place of the cover or station logo in the bar while something is chosen."""
        if self.player.source is None:
            return None
        buttons = self._buttons()
        left = buttons.get("next", buttons["stop"]).right() + 12
        side = self.COVER_SIDE
        return QRectF(left, self._bar_rect().center().y() - side / 2, side, side)

    def set_mode(self, mode: str) -> None:
        """Show the radio stations or the Plex library."""
        self.mode = mode
        self.cover_view.hide()
        if self.plex_view is not None:
            self.plex_view.setVisible(mode == "plex")
        self.update()

    @property
    def TAB(self) -> str:
        return self.mode

    def resizeEvent(self, event):
        super().resizeEvent(event)
        top = round(self.height() * self.HEADER_RATIO) + 6
        height = round(self._bar_rect().top()) - top - self.GAP
        for view in (self.plex_view, self.cover_view):
            if view is not None:
                view.setGeometry(self.MARGIN, top, self.width() - 2 * self.MARGIN, height)

    def _bar_rect(self) -> QRectF:
        top = self.height() - self.BAR_HEIGHT - 6
        return QRectF(self.MARGIN, top, self.width() - 2 * self.MARGIN, self.BAR_HEIGHT)

    def _station_rects(self) -> list[tuple[Station, QRectF]]:
        top = self.height() * self.HEADER_RATIO + 6
        rows = math.ceil(len(STATIONS) / self.COLUMNS)
        width = (self.width() - 2 * self.MARGIN - (self.COLUMNS - 1) * self.GAP) / self.COLUMNS
        height = (self._bar_rect().top() - top) / rows - self.GAP
        rects = []
        for index, station in enumerate(STATIONS):
            row, column = divmod(index, self.COLUMNS)
            left = self.MARGIN + column * (width + self.GAP)
            rects.append((station, QRectF(left, top + row * (height + self.GAP), width, height)))
        return rects

    def _buttons(self) -> dict[str, QRectF]:
        bar, size = self._bar_rect(), self.BUTTON_SIZE
        top = bar.center().y() - size / 2
        skip = {}
        if self.player.tracks:
            skip = {
                name: QRectF(bar.left() + 12 + index * (size + 8), top, size, size)
                for index, name in enumerate(("previous", "next"), start=1)
            }
        return {
            **skip,
            "stop": QRectF(bar.left() + 12, top, size, size),
        }

    def _slider_rect(self) -> QRectF:
        """Return the touch area of the volume slider; the knob stays inside it."""
        bar, buttons = self._bar_rect(), self._buttons()
        left = (self._cover_rect() or buttons["stop"]).right() + 16
        top = bar.bottom() - self.SLIDER_HEIGHT - 2
        return QRectF(left, top, bar.right() - self.PERCENT_WIDTH - left, self.SLIDER_HEIGHT)

    def _slide_to(self, x: float) -> None:
        slider = self._slider_rect().adjusted(self.KNOB_RADIUS, 0, -self.KNOB_RADIUS, 0)
        volume = max(0, min(100, round(100 * (x - slider.left()) / slider.width())))
        if volume != self.player.volume:
            self.player.set_volume(volume)

    def begin_press(self, global_pos: QPointF) -> bool:
        """Use the station or button at a screen position.

        :param global_pos: Screen position of the press.
        :type global_pos: QPointF
        :returns: False for a press on the header; a near miss must not close the page.
        :rtype: bool
        """
        pos = QPointF(self.mapFromGlobal(global_pos.toPoint()))
        if pos.y() < self.height() * self.HEADER_RATIO:
            return False
        if self.cover_view.isVisible() and self.cover_view.geometry().contains(pos.toPoint()):
            return True  # it closes itself on release
        if (cover := self._cover_rect()) is not None and cover.contains(pos):
            self.cover_view.setVisible(not self.cover_view.isVisible())
            self.cover_view.raise_()
            return True
        for station, rect in self._station_rects() if self.mode == "radio" else ():
            if rect.contains(pos):
                if station != self.player.source:
                    self.player.play(station)
                return True
        name = next((name for name, rect in self._buttons().items() if rect.contains(pos)), None)
        if name == "stop":
            self.player.stop()
        elif name in ("previous", "next"):
            self.player.skip(1 if name == "next" else -1)
        elif self._slider_rect().contains(pos):
            self._sliding = True
            self._slide_to(pos.x())
        return True

    def end_press(self) -> None:
        """Let go of the volume slider."""
        self._sliding = False

    def showEvent(self, event):
        super().showEvent(event)
        self._check_onair()
        if len(self._logos) < len(STATIONS):
            self._logo_fetcher.start()

    def _on_logos(self, logos: dict[Station, QImage]) -> None:
        size = self._station_rects()[0][1].size().toSize()
        self._logos = {station: self._tile(station, logo, size) for station, logo in logos.items()}
        square = QSize(self.COVER_PIXELS, self.COVER_PIXELS)
        self._station_covers = {station: self._tile(station, logo, square).toImage() for station, logo in logos.items()}
        self._on_player()

    @staticmethod
    def _tile(station: Station, logo: QImage, size: QSize) -> QPixmap:
        """Fill a whole button with ``logo``, with the logo's edge colour around it if need be."""
        tile = QPixmap(size)
        tile.fill(Qt.transparent)
        painter = QPainter(tile)
        painter.setRenderHint(QPainter.Antialiasing)
        shape = QPainterPath()
        shape.addRoundedRect(QRectF(tile.rect()), 12, 12)
        painter.setClipPath(shape)
        edge = logo.pixelColor(2, 2)
        painter.fillRect(tile.rect(), edge if edge.alpha() == 255 else QColor("#ffffff"))
        mode = Qt.KeepAspectRatioByExpanding if station.crop else Qt.KeepAspectRatio
        logo = logo.scaled(size, mode, Qt.SmoothTransformation)
        painter.drawImage(QPoint((size.width() - logo.width()) // 2, (size.height() - logo.height()) // 2), logo)
        if station.label:
            strip = QRectF(0, size.height() - 38, size.width(), 38)
            painter.fillRect(strip, QColor(0, 0, 0, 150))
            _draw_text(painter, strip, station.name, 22, "#ffffff", bold=True)
        painter.end()
        return tile

    def mouseMoveEvent(self, event):
        if self._sliding:
            self._slide_to(event.position().x())
        event.accept()

    def mousePressEvent(self, event):
        # accepted, so that the release comes here too
        event.accept()

    def hideEvent(self, event):
        self.end_press()
        super().hideEvent(event)

    def _status(self) -> tuple[str, str]:
        player = self.player
        if player.source is None:
            return (
                "Musique arrêtée",
                player.error or ("Choisir une radio" if self.mode == "radio" else "Choisir un album"),
            )
        if (track := player.track) is not None:
            return (track.title, " · ".join(filter(None, (track.artist, player.source.name))))
        return (
            player.source.name,
            (self._onair_text or player.title or "En direct") if player.playing else "Connexion …",
        )

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self._paint_header(painter)
        for station, rect in self._station_rects() if self.mode == "radio" else ():
            active = station == self.player.source
            if tile := self._logos.get(station):
                painter.drawPixmap(rect, tile, QRectF(tile.rect()))
                if active:
                    # a dark line inside the frame sets it off from any logo
                    painter.setBrush(Qt.NoBrush)
                    for color, inset, line in ((BG_COLOR, 6, 4), (MUSIC_COLOR, 2, 5)):
                        painter.setPen(QPen(QColor(color), line))
                        painter.drawRoundedRect(rect.adjusted(inset, inset, -inset, -inset), 12, 12)
                continue
            painter.setPen(QPen(QColor(station.color), 3) if active else Qt.NoPen)
            painter.setBrush(QColor("#2b2b2b" if active else "#1d1d1d"))
            painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 12, 12)
            _draw_note(painter, QPointF(rect.center().x(), rect.top() + rect.height() * 0.33), 34, station.color)
            name = rect.adjusted(0, rect.height() * 0.55, 0, -rect.height() * 0.1)
            _draw_text(painter, name, station.name, 24, "#ffffff", bold=True)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#1b1b1b"))
        painter.drawRoundedRect(self._bar_rect(), 12, 12)
        buttons = self._buttons()
        painter.setBrush(QColor("#333333"))
        for rect in buttons.values():
            painter.drawRoundedRect(rect, 12, 12)
        painter.setBrush(QColor("#ffffff" if self.player.source else "#666666"))
        painter.drawRect(QRectF(0, 0, 24, 24).translated(buttons["stop"].center() - QPointF(12, 12)))
        self._paint_slider(painter)
        if (cover := self._cover_rect()) is not None:
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            _draw_cover(painter, cover, self.cover_view.cover)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#ffffff"))
        for name, side in (("previous", -1), ("next", 1)):
            if name in buttons:
                center = buttons[name].center()
                arrow = QPainterPath(center + QPointF(-12 * side, -14))
                arrow.lineTo(center + QPointF(10 * side, 0))
                arrow.lineTo(center + QPointF(-12 * side, 14))
                arrow.closeSubpath()
                painter.drawPath(arrow)
                painter.drawRect(QRectF(center.x() + (10 if side > 0 else -14), center.y() - 14, 4, 28))

        slider = self._slider_rect()
        top = self._bar_rect().top() + 8
        text = QRectF(slider.left(), top, self._bar_rect().right() - 12 - slider.left(), (slider.top() - top) / 2)
        title, detail = self._status()
        _draw_line(painter, text, title, 22, "#ffffff", bold=True)
        _draw_line(painter, text.translated(0, text.height()), detail, 17, "#bbbbbb")

    def _paint_slider(self, painter: QPainter) -> None:
        area = self._slider_rect()
        track = area.adjusted(self.KNOB_RADIUS, 0, -self.KNOB_RADIUS, 0)
        y = area.center().y()
        knob = QPointF(track.left() + track.width() * self.player.volume / 100, y)
        for color, end in (("#444444", QPointF(track.right(), y)), (MUSIC_COLOR, knob)):
            painter.setPen(QPen(QColor(color), 8, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(QPointF(track.left(), y), end)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(knob, self.KNOB_RADIUS, self.KNOB_RADIUS)
        percent = QRectF(area.right(), area.top(), self.PERCENT_WIDTH, area.height())
        _draw_text(painter, percent, f"{self.player.volume} %", 24, "#ffffff", bold=True)


class LampLink(QObject):
    """Follow the lamp and change it, in background threads."""

    changed = Signal(object)  # Lamp, or None while the bridge cannot be reached
    failed = Signal(str)
    _reported = Signal(str)  # from the threads: error message, empty for a new state

    def __init__(self, hue: Hue, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.hue = hue
        self.lamp: Lamp | None = None
        self._wake = threading.Condition()
        self._waiting: OrderedDict[str, dict] = OrderedDict()  # only the newest value of each setting
        self._hold_timer = QTimer(self, singleShot=True, interval=LAMP_HOLD_MS, timeout=self._refresh)
        self._reported.connect(self._on_report)

    def start(self) -> None:
        """Connect to the bridge, and again whenever it was away."""
        for work in (self._listen, self._send):
            threading.Thread(target=work, daemon=True).start()

    def _listen(self) -> None:
        while True:
            try:
                for _change in self.hue.listen():
                    self._reported.emit("")
            except Exception as exc:
                # Thread boundary: see SensorReader._run. The Wi-Fi is off at night.
                self._reported.emit(str(exc) or type(exc).__name__)
                time.sleep(LAMP_RETRY_S)

    def _send(self) -> None:
        while True:
            with self._wake:
                while not self._waiting:
                    self._wake.wait()
                path, body = self._waiting.popitem(last=False)
            try:
                self._deliver(path, body)
            except Exception as exc:
                # Thread boundary: see SensorReader._run.
                self._reported.emit(str(exc) or type(exc).__name__)
            time.sleep(LAMP_SEND_S)

    def _deliver(self, path: str, body: dict) -> None:
        try:
            self.hue.send(path, body)
        except OSError as exc:
            # refused or lost: show again how the lamp really is
            print(f"Lamp not changed: {exc}", file=sys.stderr)
            self.hue.load()
            self._reported.emit("")

    def _on_report(self, error: str) -> None:
        if error:
            self._show(None, error)
        elif not self._hold_timer.isActive():
            self._refresh()

    def _refresh(self) -> None:
        try:
            self._show(self.hue.state())
        except LookupError as exc:
            self._show(None, str(exc))

    def _show(self, lamp: Lamp | None, error: str = "") -> None:
        if error:
            self.failed.emit(error)
        if lamp != self.lamp:
            self.lamp = lamp
            self.changed.emit(lamp)

    def _queue(self, path: str, body: dict) -> None:
        with self._wake:
            waiting = self._waiting.setdefault(path, {})
            # a white tone replaces a colour and the other way round
            for new, old in (("color", "color_temperature"), ("color_temperature", "color")):
                if new in body:
                    waiting.pop(old, None)
            waiting.update(body)
            self._wake.notify()

    def _change(self, body: dict) -> None:
        if self.lamp is None:
            return
        self._queue(*self.hue.change_lamp(body))
        self._hold_timer.start()
        self._refresh()

    def toggle(self) -> None:
        """Switch the lamp on or off."""
        if self.lamp is not None:
            self._change({"on": {"on": not self.lamp.on}})

    def set_brightness(self, percent: int) -> None:
        self._change({"on": {"on": True}, "dimming": {"brightness": percent}})

    def set_color(self, color: QColor) -> None:
        x, y = _color_to_xy(color)
        self._change({"on": {"on": True}, "color": {"xy": {"x": x, "y": y}}})

    def set_white(self, mirek: int) -> None:
        self._change({"on": {"on": True}, "color_temperature": {"mirek": mirek}})

    def recall(self, scene: Scene, moving: bool = False) -> None:
        """Start a scene, still or moving; the bridge then reports the new colours."""
        self._queue(*self.hue.recall(scene, moving))

    def set_speed(self, percent: int) -> None:
        """Change how fast the running scene moves."""
        if self.lamp is None:
            return
        for path, body in self.hue.change_speed(percent / 100):
            self._queue(path, body)
        self._hold_timer.start()
        self._refresh()

    def save_speed(self) -> None:
        """Keep the speed of the running scene for its next start."""
        scene = next((scene for scene in self.lamp.scenes if scene.moving), None) if self.lamp is not None else None
        if scene is not None and self.lamp.speed is not None:
            self._queue(*self.hue.save_speed(scene, self.lamp.speed))

    def set_automation(self, automation: Automation, enabled: bool) -> None:
        """Switch an automation on or off in the bridge, as the Hue app does."""
        self._queue(*self.hue.change_automation(automation, enabled))
        self._hold_timer.start()
        self._refresh()


class LampView(ForecastPage):
    """Switch, brightness, colour, scenes with their speed, and automations of a lamp; several take turns."""

    TAB = "lamp"
    GAP = 10
    POWER_WIDTH = 150
    PART_HEIGHT = 48
    LAMP_HEIGHT = 48
    BAR_HEIGHT = 76
    ICON_WIDTH = 64
    PERCENT_WIDTH = 92
    KNOB_RADIUS = 14
    COLUMNS = 2
    ROWS = 4
    PLAY_WIDTH = 64
    PARTS = {"color": "Couleur", "white": "Blanc", "scenes": "Scènes", "automations": "Automations"}

    def __init__(self, place: str, links: list[LampLink], parent: QWidget | None = None) -> None:
        super().__init__(place, parent)
        self.links = links
        self.link = links[0]
        self.part = "color"
        self.first = 0  # first visible scene or automation
        self._drag: str | None = None
        self._message = "Connexion …"
        for link in links:
            link.changed.connect(self._on_lamp)
            link.failed.connect(self._on_error)

    def select(self, link: LampLink) -> None:
        """Show another lamp."""
        self.end_press()
        self.link, self.first = link, 0
        self._on_lamp(link.lamp)

    def _on_lamp(self, _lamp: Lamp | None) -> None:
        if (parts := self._parts()) and self.part not in parts:
            self.part, self.first = parts[0], 0
        self.update()

    def _on_error(self, message: str) -> None:
        self._message = message if message.startswith("Lampe") else "Pont Hue injoignable"
        self.update()

    # -- Places ---------------------------------------------------------------
    def _parts(self) -> list[str]:
        """Return the parts that this lamp has."""
        lamp = self.link.lamp
        if lamp is None:
            return []
        has = {
            "color": lamp.has_color,
            "white": lamp.mirek_range is not None,
            "scenes": bool(lamp.scenes),
            "automations": bool(lamp.automations),
        }
        return [name for name in self.PARTS if has[name]]

    def _top(self) -> float:
        return self.height() * self.HEADER_RATIO + 6

    def _bar_rect(self) -> QRectF:
        top = self.height() - self.BAR_HEIGHT - 6
        return QRectF(self.MARGIN, top, self.width() - 2 * self.MARGIN, self.BAR_HEIGHT)

    def _lamp_rects(self) -> list[tuple[LampLink, QRectF]]:
        """Return the buttons that choose the lamp; none for a single one."""
        if len(self.links) < 2:
            return []
        step = self.LAMP_HEIGHT + self.GAP
        return [
            (link, QRectF(self.MARGIN, self._top() + index * step, self.POWER_WIDTH, self.LAMP_HEIGHT))
            for index, link in enumerate(self.links)
        ]

    def _power_rect(self) -> QRectF:
        top = self._top() + len(self._lamp_rects()) * (self.LAMP_HEIGHT + self.GAP)
        return QRectF(self.MARGIN, top, self.POWER_WIDTH, self._bar_rect().top() - self.GAP - top)

    def _slider_bars(self) -> dict[str, QRectF]:
        """Return the bars of the sliders; the speed shares the row while a scene moves."""
        bar, lamp = self._bar_rect(), self.link.lamp
        names = [name for name in ("brightness", "speed") if lamp is not None and getattr(lamp, name) is not None]
        width = (bar.width() + self.GAP) / max(1, len(names))
        return {
            name: QRectF(bar.left() + index * width, bar.top(), width - self.GAP, bar.height())
            for index, name in enumerate(names)
        }

    def _slider_rects(self) -> dict[str, QRectF]:
        """Return the touch areas of the sliders; the knobs stay inside them."""
        return {
            name: bar.adjusted(self.ICON_WIDTH, 0, -self.PERCENT_WIDTH, 0) for name, bar in self._slider_bars().items()
        }

    def _part_rects(self) -> dict[str, QRectF]:
        left, right = self._power_rect().right() + self.GAP, self.width() - self.MARGIN
        parts = self._parts()
        width = (right - left + self.GAP) / max(1, len(parts))
        return {
            name: QRectF(left + index * width, self._top(), width - self.GAP, self.PART_HEIGHT)
            for index, name in enumerate(parts)
        }

    def _body_rect(self) -> QRectF:
        power = self._power_rect()
        top = self._top() + self.PART_HEIGHT + self.GAP
        left = power.right() + self.GAP
        return QRectF(left, top, self.width() - self.MARGIN - left, power.bottom() - top)

    def _field_rect(self) -> QRectF:
        """Return the area of the colours; the mark can reach its edges."""
        return self._body_rect().adjusted(self.KNOB_RADIUS, self.KNOB_RADIUS, -self.KNOB_RADIUS, -self.KNOB_RADIUS)

    def _items(self) -> tuple:
        lamp = self.link.lamp
        return getattr(lamp, self.part, ()) if lamp is not None and self.part in ("scenes", "automations") else ()

    def _item_rects(self) -> list[tuple[Scene | Automation, QRectF]]:
        body, items = self._body_rect(), self._items()
        columns = self.COLUMNS if self.part == "scenes" else 1
        right = body.right() - (64 if len(items) > columns * self.ROWS else 0)
        width = (right - body.left() + self.GAP) / columns
        height = (body.height() + self.GAP) / self.ROWS
        return [
            (
                item,
                QRectF(
                    body.left() + index % columns * width,
                    body.top() + index // columns * height,
                    width - self.GAP,
                    height - self.GAP,
                ),
            )
            for index, item in enumerate(items[self.first : self.first + columns * self.ROWS])
        ]

    def _page_rects(self) -> dict[int, QRectF]:
        """Return the up and down buttons, by the number of items they move; empty if all fit."""
        size = self.ROWS * (self.COLUMNS if self.part == "scenes" else 1)
        if len(self._items()) <= size:
            return {}
        body = self._body_rect()
        half = (body.height() - self.GAP) / 2
        up = QRectF(body.right() - 54, body.top(), 54, half)
        return {-size: up, size: up.translated(0, half + self.GAP)}

    # -- Touch ----------------------------------------------------------------
    def begin_press(self, global_pos: QPointF) -> bool:
        """Use the control at a screen position.

        :param global_pos: Screen position of the press.
        :type global_pos: QPointF
        :returns: False for a press on the header; a near miss must not close the page.
        :rtype: bool
        """
        pos = QPointF(self.mapFromGlobal(global_pos.toPoint()))
        if pos.y() < self.height() * self.HEADER_RATIO:
            return False
        if (link := next((li for li, rect in self._lamp_rects() if rect.contains(pos)), None)) is not None:
            self.select(link)
            return True
        if self.link.lamp is None:
            return True
        if self._power_rect().contains(pos):
            self.link.toggle()
        elif (slider := next((n for n, rect in self._slider_rects().items() if rect.contains(pos)), None)) is not None:
            self._drag = slider
        elif (part := next((n for n, rect in self._part_rects().items() if rect.contains(pos)), None)) is not None:
            self.part, self.first = part, 0
        elif self._body_rect().contains(pos):
            if self.part in ("color", "white"):
                self._drag = self.part
            else:
                self._press_item(pos)
        self._drag_to(pos)
        self.update()
        return True

    def _press_item(self, pos: QPointF) -> None:
        for step, rect in self._page_rects().items():
            if rect.contains(pos) and 0 <= self.first + step < len(self._items()):
                self.first += step
                return
        item, rect = next(((item, rect) for item, rect in self._item_rects() if rect.contains(pos)), (None, None))
        if isinstance(item, Scene):
            # the end of a scene with several colours starts or stops their movement
            on_play = item.dynamic and pos.x() > rect.right() - self.PLAY_WIDTH
            self.link.recall(item, moving=on_play and not item.moving)
        elif isinstance(item, Automation):
            self.link.set_automation(item, not item.enabled)

    def _drag_to(self, pos: QPointF) -> None:
        lamp = self.link.lamp
        if self._drag is None or lamp is None:
            return
        if self._drag in ("brightness", "speed"):
            if (slider := self._slider_rects().get(self._drag)) is None:
                return  # the scene has just stopped
            area = slider.adjusted(self.KNOB_RADIUS, 0, -self.KNOB_RADIUS, 0)
        else:
            area = self._field_rect()
        across = max(0.0, min(1.0, (pos.x() - area.left()) / area.width()))
        down = max(0.0, min(1.0, (pos.y() - area.top()) / area.height()))
        if self._drag == "brightness":
            # 0 % would look like a broken lamp: the button switches it off
            if (percent := max(1, round(100 * across))) != round(lamp.brightness) or not lamp.on:
                self.link.set_brightness(percent)
        elif self._drag == "speed":
            if (percent := max(1, round(100 * across))) != round(100 * lamp.speed):
                self.link.set_speed(percent)
        elif self._drag == "color":
            self.link.set_color(QColor.fromHsvF(min(across, 0.9999), 1 - down, 1.0))
        elif lamp.mirek_range is not None:
            cold, warm = lamp.mirek_range
            self.link.set_white(round(warm + (cold - warm) * across))

    def end_press(self) -> None:
        """Let go of the slider or the colours."""
        drag, self._drag = self._drag, None
        if drag == "speed":
            self.link.save_speed()

    def mousePressEvent(self, event):
        # accepted, so that the moves and the release come here too
        event.accept()

    def mouseMoveEvent(self, event):
        self._drag_to(event.position())
        event.accept()

    def hideEvent(self, event):
        self.end_press()
        super().hideEvent(event)

    # -- Drawing --------------------------------------------------------------
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self._paint_header(painter)
        for link, rect in self._lamp_rects():
            self._paint_tab(painter, rect, link.hue.lamp, link is self.link)
        lamp = self.link.lamp
        if lamp is None:
            _draw_text(painter, QRectF(self.rect()), self._message, 24, MUTED_COLOR)
            return
        self._paint_power(painter, lamp)
        for name, rect in self._part_rects().items():
            self._paint_tab(painter, rect, self.PARTS[name], name == self.part)
        if self.part in ("color", "white"):
            self._paint_field(painter, lamp)
        else:
            self._paint_items(painter)
        for name, bar in self._slider_bars().items():
            self._paint_slider(painter, lamp, name, bar)

    @staticmethod
    def _paint_tab(painter: QPainter, rect: QRectF, label: str, active: bool) -> None:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#3a3a3a" if active else "#1d1d1d"))
        painter.drawRoundedRect(rect, 10, 10)
        _draw_text(painter, rect, label, 17, "#ffffff" if active else MUTED_COLOR, bold=active)

    def _paint_power(self, painter: QPainter, lamp: Lamp) -> None:
        rect = self._power_rect()
        color = _lamp_color(lamp) if lamp.on else QColor(MUTED_COLOR)
        painter.setPen(QPen(color, 3) if lamp.on else Qt.NoPen)
        painter.setBrush(QColor("#2b2b2b" if lamp.on else "#1d1d1d"))
        painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 12, 12)
        # with several lamps, the buttons above already tell the name
        lines = 84 if len(self.links) == 1 else 50
        size = min(130.0, (rect.height() - lines) * 0.85)
        center = QPointF(rect.center().x(), rect.top() + (rect.height() - lines) / 2 + 12)
        _draw_bulb(painter, center, size, color, lamp.on)
        line = QRectF(rect.left() + 6, rect.bottom() - 84, rect.width() - 12, 34)
        if len(self.links) == 1:
            _draw_text(painter, line, lamp.name, 22, "#ffffff", bold=True)
        state = ("Allumée" if lamp.on else "Éteinte") if lamp.reachable else "Sans courant ?"
        _draw_text(painter, line.translated(0, 40 if len(self.links) > 1 else 32), state, 17, "#bbbbbb")

    def _paint_field(self, painter: QPainter, lamp: Lamp) -> None:
        body, field = self._body_rect(), self._field_rect()
        across = QLinearGradient(field.left(), 0, field.right(), 0)
        painter.setPen(Qt.NoPen)
        if self.part == "color":
            for step in range(7):
                across.setColorAt(step / 6, QColor.fromHsvF(step / 6 % 1, 1.0, 1.0))
            pale = QLinearGradient(0, field.top(), 0, field.bottom())
            pale.setColorAt(0, QColor(255, 255, 255, 0))
            pale.setColorAt(1, QColor(255, 255, 255, 255))
            layers = (across, pale)
        else:
            cold, warm = lamp.mirek_range
            for step in range(9):
                across.setColorAt(step / 8, _white_color(warm + (cold - warm) * step / 8))
            layers = (across,)
        for layer in layers:
            painter.setBrush(layer)
            painter.drawRoundedRect(body, 12, 12)
        color = _lamp_color(lamp)
        if self.part == "color" and lamp.mirek is None:
            mark = QPointF(
                field.left() + max(0.0, color.hsvHueF()) * field.width(),
                field.bottom() - color.hsvSaturationF() * field.height(),
            )
        elif self.part == "white" and lamp.mirek is not None:
            cold, warm = lamp.mirek_range
            mark = QPointF(
                field.left() + (warm - lamp.mirek) / (warm - cold) * field.width(),
                field.center().y(),
            )
        else:
            return
        painter.setBrush(color)
        for ring, width in (("#000000", 6), ("#ffffff", 3)):
            painter.setPen(QPen(QColor(ring), width))
            painter.drawEllipse(mark, self.KNOB_RADIUS, self.KNOB_RADIUS)

    def _paint_items(self, painter: QPainter) -> None:
        for item, rect in self._item_rects():
            active = item.active if isinstance(item, Scene) else item.enabled
            painter.setPen(QPen(QColor(SUN_COLOR), 3) if isinstance(item, Scene) and active else Qt.NoPen)
            painter.setBrush(QColor("#1d1d1d"))
            painter.drawRoundedRect(rect.adjusted(2, 0, -2, 0), 10, 10)
            text = rect.adjusted(16, 0, -16, 0)
            if isinstance(item, Scene):
                if item.dynamic:
                    self._paint_play(painter, rect, item.moving)
                    text.setRight(rect.right() - self.PLAY_WIDTH - 4)
                _draw_line(painter, text, item.name, 20, "#ffffff", bold=active)
                continue
            text.setRight(text.right() - 76)
            if item.detail:
                _draw_line(painter, text.adjusted(0, text.height() * 0.5, 0, -4), item.detail, 14, MUTED_COLOR)
                text.setBottom(text.top() + text.height() * 0.58)
            _draw_line(painter, text, item.name, 19, "#ffffff", bold=True)
            switch = QRectF(rect.right() - 78, rect.center().y() - 16, 60, 32)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(MUSIC_COLOR if active else "#4a4a4a"))
            painter.drawRoundedRect(switch, 16, 16)
            painter.setBrush(QColor("#ffffff"))
            painter.drawEllipse(
                QPointF(switch.right() - 16 if active else switch.left() + 16, switch.center().y()), 12, 12
            )
        for step, rect in self._page_rects().items():
            usable = 0 <= self.first + step < len(self._items())
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#1d1d1d"))
            painter.drawRoundedRect(rect, 10, 10)
            side, center = (1 if step > 0 else -1), rect.center()
            painter.setPen(QPen(QColor("#ffffff" if usable else "#555555"), 4, Qt.SolidLine, Qt.RoundCap))
            for x in (-11, 11):
                painter.drawLine(center + QPointF(x, -6 * side), center + QPointF(0, 6 * side))

    def _paint_play(self, painter: QPainter, rect: QRectF, moving: bool) -> None:
        """Draw ▶, or ❚❚ while the scene moves, at the end of a scene."""
        button = QRectF(rect.right() - self.PLAY_WIDTH, rect.top() + 5, self.PLAY_WIDTH - 7, rect.height() - 10)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(SUN_COLOR if moving else "#3a3a3a"))
        painter.drawRoundedRect(button, 8, 8)
        painter.setBrush(QColor("#1d1d1d" if moving else "#ffffff"))
        center = button.center()
        if moving:
            for x in (-8, 3):
                painter.drawRect(QRectF(center.x() + x, center.y() - 9, 5, 18))
            return
        arrow = QPainterPath(center + QPointF(-7, -10))
        arrow.lineTo(center + QPointF(10, 0))
        arrow.lineTo(center + QPointF(-7, 10))
        arrow.closeSubpath()
        painter.drawPath(arrow)

    def _paint_slider(self, painter: QPainter, lamp: Lamp, name: str, bar: QRectF) -> None:
        area = self._slider_rects()[name]
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#1b1b1b"))
        painter.drawRoundedRect(bar, 12, 12)
        icon = QPointF(bar.left() + 36, bar.center().y())
        if name == "brightness":
            value, color = lamp.brightness, SUN_COLOR if lamp.on else "#777777"
            _draw_sun(painter, QRectF(icon.x() - 20, icon.y() - 20, 40, 40))
        else:
            value, color = 100 * lamp.speed, MUSIC_COLOR
            painter.setPen(QPen(QColor(color), 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            for x in (-10, 3):
                tip = icon + QPointF(x + 9, 0)
                painter.drawLine(tip - QPointF(9, 10), tip)
                painter.drawLine(tip - QPointF(9, -10), tip)
        track = area.adjusted(self.KNOB_RADIUS, 0, -self.KNOB_RADIUS, 0)
        y = area.center().y()
        knob = QPointF(track.left() + track.width() * value / 100, y)
        for line, end in (("#444444", QPointF(track.right(), y)), (color, knob)):
            painter.setPen(QPen(QColor(line), 8, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(QPointF(track.left(), y), end)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(knob, self.KNOB_RADIUS, self.KNOB_RADIUS)
        percent = QRectF(area.right(), area.top(), self.PERCENT_WIDTH, area.height())
        text_color = "#ffffff" if lamp.on else MUTED_COLOR
        _draw_text(painter, percent, f"{max(1, round(value))} %", 22, text_color, bold=True)


def _draw_handset(painter: QPainter, center: QPointF, size: float, color: str) -> None:
    painter.save()
    painter.translate(center)
    painter.rotate(-45)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(QColor(color), size * 0.16, Qt.SolidLine, Qt.FlatCap))
    painter.drawArc(QRectF(-size * 0.4, -size * 0.25, size * 0.8, size * 0.7), 15 * 16, 150 * 16)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(color))
    for side in (-1, 1):
        ear = QRectF(0, 0, size * 0.27, size * 0.24)
        ear.moveCenter(QPointF(side * size * 0.37, size * 0.08))
        painter.drawRoundedRect(ear, size * 0.06, size * 0.06)
    painter.restore()


class CallLink(QObject):
    """Follow the phone calls, and the missed ones, in background threads."""

    changed = Signal()  # the list of calls
    ringing = Signal(object)  # Call
    _received = Signal(object, bool)
    _history_received = Signal(object)

    def __init__(self, url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.url = url
        self.calls: list[Call] = []  # newest first
        self.history = History({}, 0)
        self._reported: list[Call] = []
        self._received.connect(self._on_call)
        self._history_received.connect(self._on_history)

    def start(self) -> None:
        """Connect, and again whenever the connection was lost."""
        threading.Thread(target=self._listen, daemon=True).start()
        threading.Thread(target=self._watch_history, daemon=True).start()

    def _watch_history(self) -> None:
        while True:
            try:
                self._history_received.emit(fetch_history(self.url))
            except Exception as exc:
                # Thread boundary: see SensorReader._run
                if isinstance(exc, HTTPError) and exc.code == 404:
                    return  # the service has no Fritzbox
                print(f"Missed calls not available: {exc}", file=sys.stderr)
            time.sleep(HISTORY_S)

    def _on_history(self, history: History) -> None:
        # an answer from before mark_seen() must not bring the hint back
        self.history = History(history.missed, max(history.seen, self.history.seen))
        self._update_calls()

    def mark_seen(self) -> None:
        """Take the missed calls off the clock, here and on the other screens."""
        if not any(self.history.unseen):
            return
        newest = max(self.history.missed)
        self.history = History(self.history.missed, newest)
        threading.Thread(target=self._send_seen, args=(newest,), daemon=True).start()
        self.changed.emit()

    def _send_seen(self, newest: int) -> None:
        try:
            send_seen(self.url, newest)
        except Exception as exc:
            # Thread boundary: see SensorReader._run
            print(f"Missed calls stay new on other screens: {exc}", file=sys.stderr)

    def _update_calls(self) -> None:
        self.calls = merge(self._reported, self.history.missed.values())[:CALLS_LISTED]
        self.changed.emit()

    def _listen(self) -> None:
        while True:
            try:
                for call, is_ringing in listen(self.url):
                    self._received.emit(call, is_ringing)
            except Exception as exc:
                # Thread boundary: see SensorReader._run. The Wi-Fi is off at night.
                print(f"Calls not available: {exc}", file=sys.stderr)
            time.sleep(CALL_RETRY_S)

    def _on_call(self, call: Call, is_ringing: bool) -> None:
        if call in self._reported:
            return  # every connection starts with the latest calls again
        self._reported = merge((call, *self._reported), ())[:CALLS_LISTED]
        self._update_calls()
        if is_ringing and not call.blocked:
            self.ringing.emit(call)


class CallBanner(QWidget):
    """Who is calling, over everything else; :class:`MainWindow` handles the tap that closes it."""

    closed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.call: Call | None = None
        self._timer = QTimer(self, singleShot=True, interval=CALL_SHOW_MS, timeout=self.close_call)
        self.hide()

    def show_call(self, call: Call) -> None:
        self.call = call
        self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()
        self.update()
        self._timer.start()

    def close_call(self) -> None:
        self._timer.stop()
        self.hide()
        self.closed.emit()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        width, height = self.width(), self.height()
        painter.fillRect(self.rect(), QColor(BG_COLOR))
        painter.setPen(QPen(QColor(CALL_COLOR), 4))
        painter.setBrush(QColor("#16261b"))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(12, 12, -12, -12), 24, 24)
        _draw_handset(painter, QPointF(width / 2, height * 0.24), height * 0.24, CALL_COLOR)
        row = QRectF(40, height * 0.4, width - 80, height * 0.1)
        _draw_text(painter, row, f"Appel · {self.call.time:%H:%M}", height * 0.055, "#bbbbbb")
        font = QFont()
        font.setBold(True)
        size = height * 0.17
        font.setPixelSize(int(size))
        row = QRectF(40, height * 0.5, width - 80, height * 0.22)
        # a long name gets a smaller font, a very long one is cut off
        size *= max(0.4, min(1.0, row.width() * 0.97 / max(1, QFontMetrics(font).horizontalAdvance(self.call.caller))))
        font.setPixelSize(int(size))
        caller = QFontMetrics(font).elidedText(self.call.caller, Qt.ElideRight, int(row.width()))
        _draw_text(painter, row, caller, size, "#ffffff", bold=True)
        if self.call.name:
            row = QRectF(40, height * 0.73, width - 80, height * 0.12)
            _draw_text(painter, row, self.call.number, height * 0.075, "#dddddd")


class CallsView(ForecastPage):
    """The latest phone calls, blocked ones in red and missed ones in orange."""

    TAB = "calls"

    def __init__(self, place: str, link: CallLink, parent: QWidget | None = None) -> None:
        super().__init__(place, parent)
        self._link = link
        link.changed.connect(self.update)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self._paint_header(painter)
        top = self.height() * self.HEADER_RATIO + 4
        area = QRectF(self.MARGIN, top, self.width() - 2 * self.MARGIN, self.height() - top - self.MARGIN)
        if not self._link.calls:
            _draw_text(painter, area, "Aucun appel", self.height() * 0.05, MUTED_COLOR)
            return
        row = QRectF(area.left(), area.top(), area.width(), area.height() / CALLS_LISTED)
        left, right = Qt.AlignLeft | Qt.AlignVCenter, Qt.AlignRight | Qt.AlignVCenter
        today = datetime.now().date()
        for call in self._link.calls:
            box = row.adjusted(0, 2, 0, -2)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#1b1b1b"))
            painter.drawRoundedRect(box, 10, 10)
            color = TEMP_COLOR if call.blocked else WARNING_COLOR if call.missed else CALL_COLOR
            _draw_handset(painter, QPointF(box.left() + 28, box.center().y()), box.height() * 0.6, color)
            font = QFont()
            font.setBold(True)
            font.setPixelSize(20)
            name = QFontMetrics(font).elidedText(call.caller, Qt.ElideRight, 255)
            _draw_text(painter, QRectF(box.left() + 60, box.top(), 265, box.height()), name, 20, "#ffffff", True, left)
            state = "bloqué" if call.blocked else "manqué" if call.missed else ""
            if call.message:
                state = f"message {call.message}"
            detail = " · ".join(filter(None, (call.number if call.name else "", state)))
            detail_color = color if state else MUTED_COLOR
            detail_box = QRectF(box.left() + 325, box.top(), 245, box.height())
            font.setBold(False)
            font.setPixelSize(16)
            size = 16 * min(1.0, 240 / max(1, QFontMetrics(font).horizontalAdvance(detail)))
            _draw_text(painter, detail_box, detail, size, detail_color, align=left)
            day = "" if call.time.date() == today else f"{_day_name(call.time)} {call.time.day}.{call.time.month}.  "
            _draw_text(painter, box.adjusted(572, 0, -12, 0), f"{day}{call.time:%H:%M}", 17, "#dddddd", align=right)
            row.translate(0, row.height())


class WeatherFetcher(QObject):
    """Fetch the weather in a background thread so the UI never blocks."""

    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, latitude: float, longitude: float, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.latitude = latitude
        self.longitude = longitude
        self._busy = False

    def start(self) -> None:
        """Start a fetch unless one is already running."""
        if self._busy:
            return
        self._busy = True
        threading.Thread(target=self._run, daemon=True).start()

    def _fetch(self) -> object:
        return fetch_weather(self.latitude, self.longitude)

    def _run(self) -> None:
        try:
            result = self._fetch()
        except Exception as exc:
            # Thread boundary: see SensorReader._run.
            self._busy = False
            self.failed.emit(str(exc) or type(exc).__name__)
        else:
            self._busy = False
            self.finished.emit(result)


class LightReader(WeatherFetcher):
    """Read the ambient light sensor in a background thread."""

    def __init__(self, path: str, parent: QObject | None = None) -> None:
        super().__init__(0, 0, parent)
        self.path = path

    def _fetch(self) -> object:
        return read_light(self.path)


class RadarFetcher(WeatherFetcher):
    """Fetch the radar images in a background thread."""

    def __init__(self, latitude: float, longitude: float, parent: QObject | None = None) -> None:
        super().__init__(latitude, longitude, parent)
        self._source = RadarSource(latitude, longitude)

    def _fetch(self) -> object:
        return self._source.fetch()


class MapFetcher(WeatherFetcher):
    """Fetch the radar's background map and prepare it in a background thread."""

    scale = MAP_SCALES[0]
    # increase it when the region or the look of the map changes
    CACHE_VERSION = 1

    def _cache_file(self) -> Path:
        name = f"map-v{self.CACHE_VERSION}-{self.latitude:.4f}-{self.longitude:.4f}-{self.scale}.png"
        return cache_dir() / name

    def _fetch(self) -> object:
        """Return the prepared map from the disk; downloading and darkening it takes seconds on a Pi."""
        scale, path = self.scale, self._cache_file()
        picture = QImage(str(path))
        if picture.size() == QSize(REGION_WIDTH * scale, REGION_HEIGHT * scale):
            return scale, picture
        picture = self._prepare()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # renamed when complete, so a power cut leaves no half picture
            part = path.with_suffix(".part")
            if picture.save(str(part), "PNG"):
                part.replace(path)
        except OSError as exc:
            print(f"Map not cached: {exc}", file=sys.stderr)
        return scale, picture

    def _prepare(self) -> QImage:
        tiles = fetch_map(self.latitude, self.longitude, self.scale)
        width, height = REGION_WIDTH * self.scale, REGION_HEIGHT * self.scale
        picture = QImage(width, height, QImage.Format_RGB888)
        picture.fill(QColor("#000000"))
        painter = QPainter(picture)
        for tile in tiles:
            # whole pixels, so no seams show between the tiles
            painter.drawImage(QPoint(round(tile.x), round(tile.y)), QImage.fromData(tile.image))
        painter.end()
        stride = picture.bytesPerLine()
        pixels = np.frombuffer(picture.constBits(), np.uint8).reshape(height, stride)
        dark = darken_map(pixels[:, : width * 3].reshape(height, width, 3)).tobytes()
        # copy(): the image must own its pixels, as `dark` is gone after this
        return QImage(dark, width, height, width * 3, QImage.Format_RGB888).copy()


class LogoFetcher(WeatherFetcher):
    """Load the station logos in a background thread, from the disk if possible."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(0, 0, parent)

    def _fetch(self) -> object:
        logos = {}
        for station in STATIONS:
            path = logo_file(station)
            try:
                data = path.read_bytes() if path.exists() else fetch_logo(station)
                logo = QImage.fromData(data)
                if logo.isNull():
                    continue
                if not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
            except OSError as exc:
                print(f"Logo of {station.name} unavailable: {exc}", file=sys.stderr)
                continue
            logos[station] = logo
        return logos


class SensorReader(QObject):
    """Read the sensor in a background thread so the UI never blocks.

    DHT reads retry internally and can take several seconds; running them on
    the GUI thread would freeze touch input, the clock and the quit shortcuts.
    """

    finished = Signal(float, float)
    failed = Signal(str)

    def __init__(self, sensor: str, pin: int, simulate: bool = False, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.simulate = simulate
        self.sensor = "simulated" if simulate else sensor
        self.pin = None if simulate else pin
        self._busy = False

    def start(self) -> None:
        """Start a read unless one is already running."""
        if self._busy:
            return
        self._busy = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            temp, hum = read_simulated() if self.simulate else read_sensor(self.sensor, self.pin)
        except Exception as exc:
            # Thread boundary: anything escaping here would leave `_busy` set
            # and silently stop all further reads.
            self._busy = False
            self.failed.emit(str(exc) or type(exc).__name__)
        else:
            self._busy = False
            self.finished.emit(temp, hum)


class InteractiveChartView(QChartView):
    """Chart view with drag-to-pan, wheel zoom and double-click reset."""

    def __init__(self, chart: QChart, window: MainWindow) -> None:
        super().__init__(chart)
        self.setRubberBand(QChartView.NoRubberBand)
        self.setRenderHint(QPainter.Antialiasing)
        # the labels drawn in front are not part of what the chart reports as changed
        self.setViewportUpdateMode(QChartView.FullViewportUpdate)
        self._window = window
        self._last_x: float | None = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._last_x = event.position().x()
            self.setCursor(Qt.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._last_x is not None:
            x = event.position().x()
            # dragging right reveals earlier data
            self._window.pan_by_pixels(self._last_x - x)
            self._last_x = x
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._last_x = None
            self.unsetCursor()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        self._window.reset_view()
        super().mouseDoubleClickEvent(event)

    def drawForeground(self, painter, rect):
        """Draw the labels of the value axis; QtCharts shows "…" instead of them on a low chart."""
        super().drawForeground(painter, rect)
        area, axis = self.chart().plotArea(), self.chart().axes(Qt.Vertical)[0]
        steps = axis.tickCount() - 1
        align = Qt.AlignRight | Qt.AlignVCenter
        for index in range(steps + 1):
            value = axis.min() + (axis.max() - axis.min()) * index / steps
            y = area.bottom() - area.height() * index / steps
            label = QRectF(0, y - 10, area.left() - 7, 20)
            _draw_text(painter, label, axis.labelFormat() % round(value), 15, axis.labelsColor().name(), align=align)

    def wheelEvent(self, event):
        if delta := event.angleDelta().y():
            self._window.zoom_at(1.2 if delta > 0 else 1 / 1.2, event.position().x())
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._window._place_plot(self.chart())
        # the number of drawn points depends on the width
        self._window._refresh_series()


class MainWindow(QWidget):
    def __init__(
        self,
        db_path: str | None = "readings.db",
        reader: SensorReader | None = None,
        weather_fetcher: WeatherFetcher | None = None,
        backlight: Backlight | None = None,
        radar_fetcher: RadarFetcher | None = None,
        map_fetcher: MapFetcher | None = None,
        player: Player | None = None,
        plex: Plex | None = None,
        lamp_links: list[LampLink] | None = None,
        call_link: CallLink | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("PiTempHumid")
        self.setStyleSheet(f"background-color: {BG_COLOR}; color: #ffffff;")

        sensor = os.environ.get("PI_TEMP_SENSOR", "AM2302")
        # without a sensor there is nothing to save either
        self._has_sensor = reader is not None or sensor.lower() != "none"
        self.db_path = db_path if self._has_sensor else None
        if self.db_path:
            try:
                init_db(self.db_path)
            except sqlite3.Error as exc:
                print(f"Database unavailable ({exc}); readings will not be saved", file=sys.stderr)
                self.db_path = None
        self._prune_months = _env_int("PI_TEMP_PRUNE_MONTHS", 3) if _env_flag("PI_TEMP_PRUNE_ENABLED", "1") else 0
        self._idle_ms = _env_int("PI_TEMP_CLOCK_IDLE", 60, minimum=1) * 1000
        self.window_seconds = RANGES[DEFAULT_RANGE]
        # While True, each new reading scrolls the chart to end at "now".
        # Panning or zooming into the past turns it off; double-click resets.
        self._follow_live = True
        self._live_end_ms = 0
        self._last_temp: float | None = None
        self._last_hum: float | None = None
        # Full history, sorted by time; `_times` holds the x values for bisect.
        self._times: list[int] = []
        self._temp_points: list[QPointF] = []
        self._hum_points: list[QPointF] = []

        self._reader = reader or SensorReader(
            sensor=sensor,
            pin=_env_int("PI_TEMP_PIN", DEFAULT_PIN),
            simulate=_env_flag("PI_TEMP_SIMULATE", "0"),
            parent=self,
        )
        self._reader.finished.connect(self._on_reading)
        self._reader.failed.connect(self._on_read_error)

        self._weather_enabled = weather_fetcher is not None or _env_flag("PI_TEMP_WEATHER", "1")
        self._weather_place = os.environ.get("PI_TEMP_WEATHER_NAME", "Martigny")
        self._weather_position = (
            env_float("PI_TEMP_WEATHER_LAT", DEFAULT_LATITUDE),
            env_float("PI_TEMP_WEATHER_LON", DEFAULT_LONGITUDE),
        )
        self._weather: Weather | None = None
        # only used while the radar is open
        self._radar_fetcher = radar_fetcher or RadarFetcher(*self._weather_position, parent=self)
        self._radar_fetcher.finished.connect(self._on_radar)
        self._radar_fetcher.failed.connect(self._on_radar_error)
        self._map_fetcher = map_fetcher or MapFetcher(*self._weather_position, parent=self)
        self._map_fetcher.finished.connect(self._on_map)
        self._map_fetcher.failed.connect(self._on_radar_error)
        speaker = make_speaker(
            os.environ.get("PI_TEMP_SPEAKER", DEFAULT_SPEAKER), _env_int("PI_TEMP_SPEAKER_LIMIT", 0) or None
        )
        self._player = player or Player(speaker, _env_int("PI_TEMP_VOLUME", START_VOLUME), parent=self)
        self._player.changed.connect(self._on_music)
        server = os.environ.get("PI_TEMP_PLEX", "")
        self._plex = plex or (Plex(server) if server else None)
        names = [name.strip() for name in os.environ.get("PI_TEMP_HUE_LAMP", DEFAULT_LAMP).split(",")]
        lamps = [Hue(name) for name in names if name]
        self._lamp_links = lamp_links or [LampLink(hue, self) for hue in lamps if hue.paired]
        calls_url = os.environ.get("PI_TEMP_CALLS", "")
        self._call_link = call_link or (CallLink(calls_url, self) if calls_url else None)
        self._weather_fetcher = None
        if self._weather_enabled:
            self._weather_fetcher = weather_fetcher or WeatherFetcher(*self._weather_position, parent=self)
            self._weather_fetcher.finished.connect(self._on_weather)
            self._weather_fetcher.failed.connect(self._on_weather_error)
        # where and when the last press landed, to merge touch + synthesized mouse press
        self._last_press: tuple[int, QPointF] | None = None

        self._backlight = backlight or Backlight()
        self._dim_enabled = _env_flag("PI_TEMP_DIM", "1") and self._backlight.available
        self._dim_level = env_float("PI_TEMP_DIM_LEVEL", 5)
        self._night_start = _env_minutes("PI_TEMP_DIM_START", "00:00")
        self._night_end = _env_minutes("PI_TEMP_DIM_END", "07:00")
        # Dimmed by a long press; ends with the next long press or the night.
        self._manual_dim = False
        # Switched off by a key until the next touch or key.
        self._screen_off = False
        # Brightness that suits the light in the room, in percent.
        self._day_level = 100.0
        self._light_reader = None
        if self._dim_enabled and (light_sensor := os.environ.get("PI_TEMP_LIGHT_SENSOR", "")):
            self._light_reader = LightReader(light_sensor, self)
            self._light_reader.finished.connect(self._on_light)
        self._desktop_command = shlex.split(os.environ.get("PI_TEMP_DESKTOP", ""))
        # A touch lights a dimmed screen until the idle timeout.
        self._awake = False
        self._was_night = False
        # What a short tap on the clock does once released: "chart", "wake" or switch a lamp.
        self._pending_tap: str | LampLink | None = None
        self._press_was_dimmed = False

        self._build_ui()
        self._run_prune()
        self._load_history()
        self.reset_view()

        self._read_timer = QTimer(self, timeout=self.read_once)
        self._idle_timer = QTimer(self, singleShot=True, timeout=self._on_idle)
        self._long_press_timer = QTimer(self, singleShot=True, timeout=self._on_long_press)
        if self._dim_enabled:
            QTimer(self, interval=DIM_CHECK_MS, timeout=self._apply_backlight).start()
            self._apply_backlight()
        if self._light_reader is not None:
            QTimer(self, interval=LIGHT_CHECK_MS, timeout=self._light_reader.start).start()
        # restarted by _update_clock_display() to fire right after each full minute
        self._clock_tick = QTimer(self, singleShot=True, timerType=Qt.PreciseTimer, timeout=self._update_clock_display)
        if self._prune_months:
            QTimer(self, interval=24 * 3600 * 1000, timeout=self._run_prune).start()
        self._backup_dir = os.environ.get("PI_TEMP_BACKUPS", "")
        if self._backup_dir:
            QTimer(self, interval=BACKUP_CHECK_MS, timeout=self._check_backups).start()
            self._check_backups()
        self._weather_timer = QTimer(self, singleShot=True, timeout=self.refresh_weather)
        self._radar_timer = QTimer(self, singleShot=True, timeout=self._refresh_radar)
        if self._weather_fetcher is not None:
            self.refresh_weather()
        for link in self._lamp_links:
            link.start()
        if self._call_link is not None:
            self._call_link.start()
        self._idle_timer.start(self._idle_ms)
        # Any tap or key press anywhere counts as activity for the idle clock.
        QApplication.instance().installEventFilter(self)
        if self._has_sensor:
            self._read_timer.start(_env_int("PI_TEMP_INTERVAL", 5, minimum=1) * 60 * 1000)
            self.read_once()
        if _env_flag("PI_TEMP_START_CLOCK", "1"):
            self.show_clock()

    # -- UI construction ------------------------------------------------------
    def _build_ui(self) -> None:
        self.temp_tile = ValueTile("Température", "°C", TEMP_COLOR)
        self.hum_tile = ValueTile("Humidité", "%", HUM_COLOR)
        self.climate_view = ClimatePage(self._weather_place)
        self.clock_widget = ClockFace(
            show_weather=self._weather_enabled,
            lamps=tuple(link.hue.lamp for link in self._lamp_links),
            show_climate=self._has_sensor,
        )
        self.week_view = WeekView(self._weather_place)
        self.radar_view = RadarView(self._weather_place, *self._weather_position)
        self.radar_view.tapped.connect(self.show_clock)
        self.music_view = MusicView(self._weather_place, self._player, self._plex)
        self.music_view.clock_button = self.clock_widget.music_button
        self.music_view.picture_changed.connect(self._show_picture)
        pages = [self.climate_view, self.week_view, self.radar_view, self.music_view]
        self.lamp_view = None
        if self._lamp_links:
            self.lamp_view = LampView(self._weather_place, self._lamp_links)
            for link, button in zip(self._lamp_links, self.clock_widget.lamp_buttons, strict=True):
                link.changed.connect(button.set_lamp)
            pages.append(self.lamp_view)
        self.calls_view = None
        if self._call_link is not None:
            self.calls_view = CallsView(self._weather_place, self._call_link)
            self._call_link.ringing.connect(self._on_ringing)
            self._call_link.changed.connect(self._on_calls)
            pages.append(self.calls_view)
        optional = {
            "climate": self._has_sensor,
            "plex": self._plex,
            "lamp": self._lamp_links,
            "calls": self._call_link,
        }
        missing = {name for name, part in optional.items() if not part}
        for page in pages:
            page.tabs = tuple(tab for tab in page.TABS if tab[0] not in missing)
        self._stack = QStackedLayout()
        for widget in (*pages, self.clock_widget):
            self._stack.addWidget(widget)

        controls = QHBoxLayout()
        controls.setSpacing(6)
        controls.setContentsMargins(ForecastPage.MARGIN, 2, ForecastPage.MARGIN, 0)
        self.range_buttons = QButtonGroup(self)  # exclusive: one stays pressed
        for name, seconds in RANGES.items():
            button = QPushButton(name, checkable=True, checked=name == DEFAULT_RANGE, focusPolicy=Qt.NoFocus)
            button.setFont(_font(15, bold=True))
            button.setFixedSize(130, TOUCH_HEIGHT)
            button.setStyleSheet(
                f"QPushButton {{ background: #1d1d1d; color: {MUTED_COLOR}; border: none; border-radius: 10px; }}"
                "QPushButton:checked { background: #3a3a3a; color: #ffffff; }"
            )
            # `clicked` also fires for the pressed button: it returns to "now" after a pan
            button.clicked.connect(lambda _checked=False, seconds=seconds: self.set_range(seconds))
            self.range_buttons.addButton(button, seconds)
            controls.addWidget(button)
        self.status_label = QLabel()
        self.status_label.setFont(_font(13))
        self.status_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # long error messages wrap instead of widening the window past the screen
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        controls.addWidget(self.status_label, stretch=1)
        self.clear_button = QPushButton("Effacer…", focusPolicy=Qt.NoFocus)
        self.clear_button.setFont(_font(13))
        self.clear_button.setFixedSize(110, TOUCH_HEIGHT)
        self.clear_button.setStyleSheet(
            f"QPushButton {{ background: #1d1d1d; color: {MUTED_COLOR}; border: none; border-radius: 10px; }}"
        )
        self.clear_button.clicked.connect(self.clear_data)
        controls.addSpacing(8)
        controls.addWidget(self.clear_button)

        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        tiles.setContentsMargins(ForecastPage.MARGIN, 0, ForecastPage.MARGIN, 0)
        tiles.addWidget(self.temp_tile)
        tiles.addWidget(self.hum_tile)
        self.climate_view.content.addLayout(tiles)
        self.climate_view.content.addWidget(self._build_charts(), stretch=1)
        self.climate_view.content.addLayout(controls)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 8)
        layout.addLayout(self._stack)
        self.call_banner = CallBanner(self)
        self.call_banner.closed.connect(self._on_call_closed)

    def _build_charts(self) -> QWidget:
        """Build the temperature chart above the humidity chart; both show the same time range."""
        self.temp_series, self.x_axis, self.y_temp, self.chart_view = self._build_chart(TEMP_COLOR, "%d")
        self.hum_series, self.hum_x_axis, self.y_hum, self.hum_view = self._build_chart(HUM_COLOR, "%d%%")
        self.chart = self.chart_view.chart()
        # the time labels below the humidity chart serve both
        self.x_axis.setLabelsVisible(False)
        charts = QWidget()
        layout = QVBoxLayout(charts)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.chart_view, stretch=10)
        layout.addWidget(self.hum_view, stretch=11)
        return charts

    def _build_chart(self, color: str, label_format: str) -> tuple:
        series = QLineSeries()
        series.setPen(QPen(QColor(color), 3))
        chart = QChart()
        chart.addSeries(series)
        chart.legend().setVisible(False)
        chart.setBackgroundBrush(QColor(BG_COLOR))
        chart.setPlotAreaBackgroundBrush(QColor(28, 28, 28))
        chart.setPlotAreaBackgroundVisible(True)
        # the default margins and rounded background waste a lot of the small screen
        chart.setBackgroundRoundness(0)
        chart.layout().setContentsMargins(0, 0, 0, 0)
        chart.setMargins(QMargins(0, 0, 0, 0))

        # A category axis lets _update_time_ticks() put labels on round local
        # times; QDateTimeAxis can only split the range into equal parts.
        x_axis = QCategoryAxis()
        x_axis.setLabelsPosition(QCategoryAxis.AxisLabelsPositionOnValue)
        x_axis.setLabelsColor(QColor(180, 180, 180))
        # InteractiveChartView draws the labels
        y_axis = QValueAxis(labelFormat=label_format, labelsVisible=False)
        y_axis.setLabelsColor(QColor(color))
        for axis, alignment in ((x_axis, Qt.AlignBottom), (y_axis, Qt.AlignLeft)):
            axis.setLabelsFont(_font(13))
            axis.setGridLineColor(QColor("#444444"))
            axis.setLinePenColor(QColor("#666666"))
            chart.addAxis(axis, alignment)
            series.attachAxis(axis)
        view = InteractiveChartView(chart, self)
        view.setMinimumHeight(100)
        return series, x_axis, y_axis, view

    def _place_plot(self, chart: QChart) -> None:
        # fixed margins keep the time axes of both charts exactly below each other
        bottom = 13 if chart is self.chart else 28
        chart.setPlotArea(QRectF(chart.rect()).adjusted(52, 10, -ForecastPage.MARGIN, -bottom))
        # the axes follow only with the next layout
        chart.layout().invalidate()
        chart.layout().activate()

    # -- Readings -------------------------------------------------------------
    def read_once(self) -> None:
        """Start a background sensor read; the result arrives via a signal."""
        self._reader.start()

    def _on_reading(self, temp: float, hum: float) -> None:
        self._last_temp, self._last_hum = temp, hum
        if self.db_path:
            try:
                save_reading(self.db_path, temp, hum, self._reader.sensor, self._reader.pin)
            except sqlite3.Error as exc:
                print(f"Failed to save reading: {exc}", file=sys.stderr)
        self._append_points([(_now_ms(), temp, hum)])
        self._show_values(datetime.now())
        if self._follow_live:
            self.reset_view()
        if self.is_clock_shown():
            self._update_clock_display()

    def _on_read_error(self, message: str) -> None:
        self.status_label.setText(f"<span style='color:{TEMP_COLOR}'>Erreur : {escape(message)}</span>")

    def _show_values(self, when: datetime) -> None:
        self.temp_tile.set_values(self._last_temp, self._trend(self._temp_points, TEMP_TREND))
        self.hum_tile.set_values(self._last_hum, self._trend(self._hum_points, HUM_TREND), _comfort(self._last_hum))
        self.status_label.setText(f"<span style='color:{MUTED_COLOR}'>Mesure : {when:%H:%M}</span>")

    def _mean(self, points: list[QPointF], start_ms: int, end_ms: int) -> float | None:
        values = [point.y() for point in points[bisect_left(self._times, start_ms) : bisect_right(self._times, end_ms)]]
        return sum(values) / len(values) if values else None

    def _trend(self, points: list[QPointF], threshold: float) -> int | None:
        now = _now_ms()
        recent = self._mean(points, now - TREND_MEAN_MS, now)
        earlier = self._mean(points, now - TREND_SPAN_MS - TREND_MEAN_MS, now - TREND_SPAN_MS)
        if recent is None or earlier is None:
            return None
        change = recent - earlier
        return 0 if abs(change) < threshold else int(math.copysign(1, change))

    def _append_points(self, points: list[tuple[int, float, float]]) -> None:
        """Add readings, sorted by time and newer than the existing ones."""
        for ms, temp, hum in points:
            self._times.append(ms)
            self._temp_points.append(QPointF(ms, temp))
            self._hum_points.append(QPointF(ms, hum))
        if (excess := len(self._times) - MAX_HISTORY) > 0:
            for history in (self._times, self._temp_points, self._hum_points):
                del history[:excess]
        self._refresh_series()

    def _refresh_series(self) -> None:
        """Give the chart only the visible points, thinned to about one per pixel.

        QtCharts recomputes every point of a series on each redraw, so passing
        the full history made panning slow on a Pi.
        """
        start, end = self._view_range_ms()
        # one point beyond each edge so the lines reach the plot borders
        lo = max(0, bisect_left(self._times, start) - 1)
        hi = min(len(self._times), bisect_right(self._times, end) + 1)
        width = self.chart_view.width()
        limit = width if width >= 100 else 800
        for series, history in ((self.temp_series, self._temp_points), (self.hum_series, self._hum_points)):
            visible = _thin(history[lo:hi], limit)
            # replace() updates the chart once; append(list) once per point
            series.replace(visible)
            tile = self.temp_tile if series is self.temp_series else self.hum_tile
            shown = [point.y() for point in visible if start <= point.x() <= end]
            tile.set_extremes((min(shown), max(shown)) if shown else None)
            if visible:
                values = [point.y() for point in visible]
                axis, min_span = (self.y_temp, 4) if series is self.temp_series else (self.y_hum, 10)
                axis_start, axis_end, ticks = _nice_range(min(values), max(values), min_span)
                axis.setRange(axis_start, axis_end)
                axis.setTickCount(ticks)

    def _load_history(self) -> None:
        if not self.db_path:
            return
        try:
            rows = get_recent_readings(self.db_path, limit=MAX_HISTORY)
        except sqlite3.Error as exc:
            print(f"Failed to load history: {exc}", file=sys.stderr)
            return
        points = []
        for ts_iso, temp, hum, _sensor, _pin in rows:
            try:
                ts = datetime.fromisoformat(ts_iso)
            except (TypeError, ValueError):
                continue
            points.append((int(ts.timestamp() * 1000), float(temp), float(hum)))
        if not points:
            return
        self._append_points(points)
        last_ms, self._last_temp, self._last_hum = points[-1]
        # stored timestamps are UTC; fromtimestamp converts to local time
        self._show_values(datetime.fromtimestamp(last_ms / 1000))

    def _confirm_clear(self) -> bool:
        box = QMessageBox(QMessageBox.Warning, "Effacer", "Effacer toutes les mesures enregistrées ?", parent=self)
        box.setInformativeText("Elles ne peuvent pas être récupérées.")
        box.setFont(_font(14))
        box.setStyleSheet("QPushButton { min-width: 150px; min-height: 52px; background: #333333; }")
        clear = box.addButton("Tout effacer", QMessageBox.DestructiveRole)
        cancel = box.addButton("Annuler", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is clear

    def clear_data(self) -> None:
        """Delete all stored readings after confirmation and empty the charts."""
        if not self._confirm_clear():
            return
        if self.db_path:
            try:
                clear_readings(self.db_path)
            except sqlite3.Error as exc:
                self._on_read_error(str(exc))
                return
        for history in (self._times, self._temp_points, self._hum_points):
            history.clear()
        self._refresh_series()
        self._last_temp = self._last_hum = None
        for tile in (self.temp_tile, self.hum_tile):
            tile.set_values(None, None)
        self.status_label.setText(f"<span style='color:{MUTED_COLOR}'>Mesures effacées</span>")

    def _run_prune(self) -> None:
        if not (self.db_path and self._prune_months):
            return
        try:
            deleted = prune_old_readings(self.db_path, months=self._prune_months)
        except sqlite3.Error as exc:
            print(f"Prune failed: {exc}", file=sys.stderr)
            return
        if deleted:
            print(f"Pruned {deleted} readings older than {self._prune_months} months")

    # -- Chart view -----------------------------------------------------------
    def _view_range_ms(self) -> tuple[int, int]:
        return int(self.x_axis.min()), int(self.x_axis.max())

    def _set_view(self, start_ms: int, end_ms: int) -> None:
        # Shift the range back so it never extends into the future.
        span = end_ms - start_ms
        end_ms = min(end_ms, _now_ms())
        start_ms = max(0, end_ms - span)
        for axis in (self.x_axis, self.hum_x_axis):
            axis.setRange(start_ms, end_ms)
        self._update_time_ticks(start_ms, end_ms)
        self._refresh_series()

    def _update_time_ticks(self, start_ms: int, end_ms: int) -> None:
        width = self.chart.plotArea().width()
        max_ticks = max(2, int((width if width >= 100 else 600) / TIME_LABEL_PX))
        ticks = _time_ticks(start_ms, end_ms, max_ticks)
        for axis in (self.x_axis, self.hum_x_axis):
            for label in axis.categoriesLabels():
                axis.remove(label)
            axis.setStartValue(start_ms)
            for index, (ms, label) in enumerate(ticks):
                # category labels must be unique, but "06:00" can recur on another
                # day; invisible zero-width spaces tell them apart
                axis.append(label + "\u200b" * index, ms)

    def reset_view(self) -> None:
        """Show the configured time window ending now and follow new readings."""
        self._follow_live = True
        now = self._live_end_ms = _now_ms()
        self._set_view(now - self.window_seconds * 1000, now)

    def _keeps_live(self, end_ms: int, span_ms: int, width: float) -> bool:
        # Compare with the end of the last live view, not with "now": the axis
        # end lags "now" by up to one poll interval, so any tiny pan or a zoom
        # anchored at the right edge would otherwise count as leaving live.
        return end_ms >= self._live_end_ms - LIVE_SLACK_PX * span_ms / width

    def pan_by_pixels(self, dx_px: float) -> None:
        """Shift the time axis by ``dx_px`` pixels; positive moves towards now."""
        width = self.chart.plotArea().width()
        if width <= 0:
            return
        start, end = self._view_range_ms()
        delta = int(dx_px * (end - start) / width)
        self._follow_live = self._keeps_live(end + delta, end - start, width)
        self._set_view(start + delta, end + delta)

    def zoom_at(self, factor: float, x_px: float) -> None:
        """Zoom by ``factor`` (>1 zooms in), keeping the time under ``x_px`` in place."""
        area = self.chart.plotArea()
        if area.width() <= 0:
            return
        rel = min(1.0, max(0.0, (x_px - area.left()) / area.width()))
        start, end = self._view_range_ms()
        anchor = start + (end - start) * rel
        new_start = int(anchor - (anchor - start) / factor)
        new_end = int(anchor + (end - anchor) / factor)
        if new_end - new_start < MIN_SPAN_MS:
            return
        self._follow_live = self._keeps_live(new_end, new_end - new_start, area.width())
        self._set_view(new_start, new_end)

    def set_range(self, seconds: int) -> None:
        """Show the last ``seconds`` seconds, ending now."""
        self.window_seconds = seconds
        self.reset_view()

    # -- Clock ----------------------------------------------------------------
    def is_clock_shown(self) -> bool:
        return self._stack.currentWidget() is self.clock_widget

    def show_clock(self) -> None:
        """Show the full-size clock."""
        self._stack.setCurrentWidget(self.clock_widget)
        self._update_clock_display(animate=False)

    def is_climate_shown(self) -> bool:
        return self._stack.currentWidget() is self.climate_view

    def show_climate(self) -> None:
        """Show the charts of room temperature and humidity in place of the clock."""
        self._show_page(self.climate_view)

    def is_week_shown(self) -> bool:
        return self._stack.currentWidget() is self.week_view

    def show_week(self) -> None:
        """Show the seven-day forecast in place of the clock."""
        self._show_page(self.week_view)

    def is_radar_shown(self) -> bool:
        return self._stack.currentWidget() is self.radar_view

    def show_radar(self) -> None:
        """Show the precipitation radar in place of the clock."""
        if self.is_clock_shown():
            self.radar_view.reset_view()
        self._show_page(self.radar_view)
        self._refresh_radar()

    def is_music_shown(self) -> bool:
        return self._stack.currentWidget() is self.music_view

    def show_music(self, mode: str | None = None) -> None:
        """Show the "radio" or "plex" page in place of the clock, or the one used last."""
        if mode is not None:
            self.music_view.set_mode(mode)
        self._show_page(self.music_view)

    def is_lamp_shown(self) -> bool:
        return self.lamp_view is not None and self._stack.currentWidget() is self.lamp_view

    def show_lamp(self) -> None:
        """Show the page of the lamp in place of the clock."""
        self._show_page(self.lamp_view)

    def is_calls_shown(self) -> bool:
        return self.calls_view is not None and self._stack.currentWidget() is self.calls_view

    def show_calls(self) -> None:
        """Show the latest phone calls in place of the clock; the missed ones are seen then."""
        self._show_page(self.calls_view)
        self._call_link.mark_seen()

    def _on_calls(self) -> None:
        if self.is_calls_shown():
            self._call_link.mark_seen()
        self.clock_widget.set_missed(*self._call_link.history.unseen)

    def _check_backups(self) -> None:
        try:
            overdue = find_overdue(self._backup_dir, datetime.now().astimezone())
        except (OSError, ValueError) as exc:
            print(f"Dates of the backups not available: {exc}", file=sys.stderr)
            return
        self.clock_widget.set_overdue(overdue)

    def _on_ringing(self, call: Call) -> None:
        self._player.set_quiet(True)
        self.call_banner.show_call(call)
        self._apply_backlight()

    def _on_call_closed(self) -> None:
        self._player.set_quiet(False)
        self._apply_backlight()

    def _on_music(self) -> None:
        self.clock_widget.music_button.set_active(self._player.source is not None)

    def _show_picture(self) -> None:
        self.clock_widget.music_button.set_picture(self.music_view.cover_view.cover)

    def _show_page(self, page: ForecastPage) -> None:
        self._clock_tick.stop()
        self._stack.setCurrentWidget(page)

    def on_user_activity(self, press_pos: QPointF | None = None) -> None:
        """React to a press or key and restart the idle countdown.

        A dimmed screen first only lights up. On the clock a tap opens the
        chart when released (the forecast without a sensor), and holding it toggles dimming (see
        :meth:`on_user_release`). A tap on the weather strip opens the week
        view, one on the rain bar the radar, one on the note the music and
        one on the missed calls their list.
        The lamp is switched by a tap and opens its page when held.
        Their tabs switch between them; a tap elsewhere returns to the clock,
        on the radar map only when released, as it can also be dragged, and
        on the climate, music and lamp pages only from the header. During a
        call a tap only closes its banner.

        :param press_pos: Screen position of a tap or click, if any.
        :type press_pos: QPointF | None
        """
        self._idle_timer.start(self._idle_ms)
        if press_pos is not None:
            now = _now_ms()
            last, self._last_press = self._last_press, (now, press_pos)
            if (
                last is not None
                and now - last[0] < TAP_DEDUP_MS
                and (press_pos - last[1]).manhattanLength() <= TAP_DEDUP_PX
            ):
                return
        if press_pos is not None and self.call_banner.isVisible():
            self.call_banner.close_call()
            return
        was_dimmed = self.is_dimmed()
        self._awake = True
        self._screen_off = False
        self._apply_backlight()
        on_strip = _hit(self.clock_widget.weather_strip, press_pos)
        on_rain = _hit(self.clock_widget.rain_bar, press_pos)
        on_music = _hit(self.clock_widget.music_button, press_pos)
        on_missed = _hit(self.clock_widget.missed_button, press_pos)
        buttons = zip(self._lamp_links, self.clock_widget.lamp_buttons, strict=True)
        on_lamp = next((link for link, button in buttons if _hit(button, press_pos)), None)
        if press_pos is not None and self.is_clock_shown() and not (on_strip or on_rain or on_music or on_missed):
            self._pending_tap = "wake" if was_dimmed else on_lamp or "chart"
            self._press_was_dimmed = was_dimmed
            self._long_press_timer.start(LONG_PRESS_MS)
            return
        if was_dimmed:
            return
        page = self._stack.currentWidget()
        if page is self.climate_view and (press_pos is None or QApplication.activeModalWidget() is not None):
            return  # the mouse wheel zooms, and a dialog may cover the bar
        if isinstance(page, ForecastPage):
            tab = page.tab_at(press_pos) if press_pos is not None else None
            if tab is None and press_pos is not None and page.begin_press(press_pos):
                return
            pages = {
                "climate": self.show_climate,
                "week": self.show_week,
                "radar": self.show_radar,
                "lamp": self.show_lamp,
                "calls": self.show_calls,
            }
            if tab in ("radio", "plex"):
                self.show_music(tab)
                return
            pages.get(tab, self.show_clock)()
        elif self.is_clock_shown():
            if on_strip:
                self.show_week()
            elif on_rain:
                self.show_radar()
            elif on_music:
                self.show_music()
            elif on_missed:
                self.show_calls()
            else:
                self._show_first_page()

    def on_user_release(self) -> None:
        """Finish a short tap on the clock: switch the lamp or open the chart, unless it only woke the screen."""
        self.music_view.end_press()
        if self.lamp_view is not None:
            self.lamp_view.end_press()
        if not self._long_press_timer.isActive():
            # no tap pending, or the long press already fired
            return
        self._long_press_timer.stop()
        pending, self._pending_tap = self._pending_tap, None
        if pending == "chart" and self.is_clock_shown():
            self._show_first_page()
        elif isinstance(pending, LampLink):
            pending.toggle()

    def _show_first_page(self) -> None:
        (self.show_climate if self._has_sensor else self.show_week)()

    def on_key(self, key: int) -> bool:
        """Handle the keys beside the screen, if it has any: F1 clock, F2 music, F3 desktop, F screen.

        :param key: Qt key code.
        :type key: int
        :returns: False for any other key.
        :rtype: bool
        """
        if key == Qt.Key_F:
            self.toggle_screen()
            return True
        if key == Qt.Key_F3 and self._desktop_command:
            # the service manager then ends this app
            QProcess.startDetached(self._desktop_command[0], self._desktop_command[1:])
            return True
        show = {Qt.Key_F1: self.show_clock, Qt.Key_F2: self.show_music}.get(key)
        if show is None:
            return False
        self._idle_timer.start(self._idle_ms)
        self._awake, self._screen_off = True, False
        self._apply_backlight()
        show()
        return True

    def eventFilter(self, obj, event):
        # runs for every event in the app, so keep it minimal
        kind = event.type()
        if kind == QEvent.KeyPress and (event.isAutoRepeat() or self.on_key(event.key())):
            return True
        if kind in ACTIVITY_EVENTS:
            self.on_user_activity(_press_position(event))
        elif kind in RELEASE_EVENTS:
            self.on_user_release()
        return False

    def _on_idle(self) -> None:
        self._awake = False
        self.show_clock()
        self._apply_backlight()

    # -- Backlight ------------------------------------------------------------
    def is_night(self) -> bool:
        now = datetime.now()
        return _in_window(now.hour * 60 + now.minute, self._night_start, self._night_end)

    def is_dimmed(self) -> bool:
        """Tell whether the backlight should be at the dim level right now."""
        lit = self._awake or self.call_banner.isVisible()
        return self._dim_enabled and (self._screen_off or self._manual_dim or self.is_night()) and not lit

    def toggle_screen(self) -> None:
        """Switch the screen off, or on again; a touch or a call lights it as well."""
        if not self._dim_enabled:
            return
        self._screen_off = not self._screen_off
        self._awake = not self._screen_off
        self._idle_timer.start(self._idle_ms)
        self._apply_backlight()

    def _on_light(self, light: float) -> None:
        """Move towards the brightness that suits the light; slowly, as a passing shadow should not show."""
        self._day_level += LIGHT_STEP * (percent_for_light(light, LIGHT_CURVE) - self._day_level)
        self._apply_backlight()

    def toggle_dim(self) -> None:
        """Dim at once, or undo dimming if the screen was dim before the press."""
        if self._press_was_dimmed:
            self._manual_dim = False
            self._awake = True
        else:
            self._manual_dim = True
            self._awake = False
        self._apply_backlight()

    def _on_long_press(self) -> None:
        pending, self._pending_tap = self._pending_tap, None
        if isinstance(pending, LampLink):
            self.lamp_view.select(pending)
            self.show_lamp()
        elif self._dim_enabled:
            self.toggle_dim()

    def _apply_backlight(self) -> None:
        if not self._dim_enabled:
            return
        night = self.is_night()
        if self._was_night and not night:
            # morning: a manual dim from the evening should not last all day
            self._manual_dim = False
        self._was_night = night
        dimmed_level = 0 if self._screen_off else self._dim_level
        self._backlight.set_percent(dimmed_level if self.is_dimmed() else self._day_level)

    # -- Weather --------------------------------------------------------------
    def refresh_weather(self) -> None:
        """Fetch the weather in the background; the result arrives via a signal."""
        if self._weather_fetcher is not None:
            self._weather_fetcher.start()

    def _on_weather(self, weather: Weather) -> None:
        self._weather = weather
        pages = (self.climate_view, self.week_view, self.radar_view, self.music_view, self.lamp_view, self.calls_view)
        for view in (self.clock_widget.weather_strip, *pages):
            if view is not None:
                view.set_weather(weather)
        self._update_rain()
        self._weather_timer.start(WEATHER_REFRESH_MS)

    def _on_weather_error(self, message: str) -> None:
        # keep showing the last forecast; it is dimmed once it gets old
        print(f"Weather update failed: {message}", file=sys.stderr)
        self._weather_timer.start(WEATHER_RETRY_MS)

    def _update_rain(self) -> None:
        now = datetime.now()
        self.clock_widget.set_rain(self._weather.rain_from(now) if self._weather else (), now)

    def _refresh_radar(self) -> None:
        """Fetch new radar images if ours are old, and keep checking while the radar is open."""
        if not self.is_radar_shown():
            return
        radar = self.radar_view.radar
        if radar is None or (datetime.now() - radar.fetched).total_seconds() > RADAR_REFRESH_S:
            self._radar_fetcher.start()
        self._load_map()
        self._radar_timer.start(RADAR_CHECK_MS)

    def _on_radar(self, radar: Radar) -> None:
        self.radar_view.set_radar(radar)

    def _load_map(self) -> None:
        if (scale := self.radar_view.missing_map()) is not None:
            self._map_fetcher.scale = scale
            self._map_fetcher.start()

    def _on_map(self, result: tuple[int, QImage]) -> None:
        self.radar_view.set_map(*result)
        # then the detailed one for closer views
        self._load_map()

    def _on_radar_error(self, message: str) -> None:
        print(f"Radar update failed: {message}", file=sys.stderr)
        self.radar_view.set_error()
        self._radar_timer.start(RADAR_RETRY_MS)

    def _update_clock_display(self, animate: bool = True) -> None:
        now = QDateTime.currentDateTime()
        face = self.clock_widget
        face.hours_card.set_text(now.toString("HH"), animate)
        face.minutes_card.set_text(now.toString("mm"), animate)
        date_text = FRENCH.toString(now.date(), "dddd d MMMM")
        face.set_info(date_text[:1].upper() + date_text[1:], self._last_temp, self._last_hum)
        # the strip starts at today, so it moves on at midnight without a new fetch
        face.weather_strip.update()
        self._update_rain()
        time = now.time()
        self._clock_tick.start(60_000 - time.second() * 1000 - time.msec() + 20)

    # -- Shutdown -------------------------------------------------------------
    def shutdown(self) -> None:
        """Stop all timers and the music, release the sensor GPIO line and restore full brightness."""
        for timer in self.findChildren(QTimer):
            timer.stop()
        self._player.shutdown()
        if self._dim_enabled:
            self._backlight.set_percent(100)
        cleanup_dht_device()


def _apply_dark_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    palette = QPalette()
    for role, color in (
        (QPalette.Window, QColor(18, 18, 18)),
        (QPalette.WindowText, Qt.white),
        (QPalette.Base, QColor(28, 28, 28)),
        (QPalette.AlternateBase, QColor(38, 38, 38)),
        (QPalette.Text, Qt.white),
        (QPalette.Button, QColor(35, 35, 35)),
        (QPalette.ButtonText, Qt.white),
        (QPalette.Highlight, QColor(42, 130, 218)),
        (QPalette.HighlightedText, Qt.black),
    ):
        palette.setColor(role, color)
    app.setPalette(palette)


def _install_quit_handlers(app: QApplication, window: QWidget) -> None:
    # Keyboard: Esc or Ctrl+Q quits. Window-scoped so Esc still dismisses
    # dialogs like the clear confirmation.
    for seq in (QKeySequence(Qt.Key_Escape), QKeySequence("Ctrl+Q")):
        QShortcut(seq, window, activated=app.quit)
    # Signals: Ctrl+C in the terminal or `pkill` quit cleanly so the
    # aboutToQuit cleanup runs and GPIO lines are released.
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.quit())
    # Python only runs signal handlers when the interpreter gets control;
    # a periodic no-op timer wakes it up from inside Qt's event loop.
    QTimer(app, interval=250, timeout=lambda: None).start()


def main(argv: list[str] | None = None) -> None:
    """Start the Qt application.

    If ``QT_QPA_PLATFORM`` is not set and ``PIQT_FORCE_EGLFS`` is, the
    ``eglfs`` platform is used to run fullscreen on embedded devices.
    """
    if os.environ.get("PIQT_FORCE_EGLFS") and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "eglfs"
    eglfs = os.environ.get("QT_QPA_PLATFORM") == "eglfs"
    if eglfs:
        # Lay out in real screen pixels. Qt otherwise derives a scale factor
        # from the reported physical size, which makes text too big and lets
        # touch positions drift away from the drawn buttons.
        os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")

    app = QApplication(argv if argv is not None else sys.argv)
    app.setWindowIcon(QIcon(os.path.join(PKG_DIR, "icon.svg")))
    _apply_dark_theme(app)

    window = MainWindow(db_path=os.environ.get("PI_TEMP_DB", "readings.db"))
    app.aboutToQuit.connect(window.shutdown)
    _install_quit_handlers(app, window)
    screen = app.primaryScreen()
    print(
        f"Screen {screen.size().width()}x{screen.size().height()}, scale {screen.devicePixelRatio()},"
        f" {screen.logicalDotsPerInch():.0f} dpi",
        file=sys.stderr,
    )
    if eglfs:
        # Fullscreen from the start, so the first layout already has the final size.
        window.showFullScreen()
    else:
        window.resize(800, 480)
        window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
