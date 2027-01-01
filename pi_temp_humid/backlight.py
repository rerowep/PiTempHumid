"""Display backlight brightness through ``/sys/class/backlight``.

The official Raspberry Pi touch display can show up twice (``rpi_backlight``
from the firmware overlay and ``10-0045`` on I2C); brightness is written to
every device found. The files are group-writable for ``video``, so no root
is needed. ``bl_power`` (fully off) is root-only and left alone.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SYSFS_BACKLIGHT = Path("/sys/class/backlight")
LIGHT_TIMEOUT_S = 5
# raw value of the reTerminal's LTR-303 at its highest gain, and the brightness in percent for it:
# a dark room gives 5 to 10, a lamp 145
LIGHT_CURVE = ((0, 6), (5, 8), (150, 59), (1000, 100))


class Backlight:
    """Set the brightness of all backlight devices below ``base``.

    :param base: Directory holding one subdirectory per backlight device.
    :type base: Path
    """

    def __init__(self, base: Path = SYSFS_BACKLIGHT) -> None:
        self.devices = (
            sorted(path for path in base.glob("*") if (path / "brightness").exists()) if base.is_dir() else []
        )
        self.percent: float | None = None

    @property
    def available(self) -> bool:
        return bool(self.devices)

    def set_percent(self, percent: float) -> None:
        """Set every device to ``percent`` of its maximum.

        Any level above 0 stays at least 1 so the display never goes fully
        dark by rounding. Unchanged levels are not written again.

        :param percent: Brightness from 0 to 100.
        :type percent: float
        """
        percent = min(100.0, max(0.0, percent))
        if percent == self.percent:
            return
        self.percent = percent
        for device in self.devices:
            try:
                maximum = int((device / "max_brightness").read_text())
                value = round(maximum * percent / 100)
                if percent > 0:
                    value = max(1, value)
                (device / "brightness").write_text(str(value))
            except (OSError, ValueError) as exc:
                print(f"Backlight {device.name}: {exc}", file=sys.stderr)


def read_light(path: str) -> float:
    """Read an ambient light sensor.

    In a process of its own, as a driver that hangs would block its reader for good.

    :param path: File of the sensor, e.g. ``/sys/bus/iio/devices/iio:device0/in_intensity_both_raw``.
    :type path: str
    :returns: Raw value of the sensor.
    :rtype: float
    :raises OSError: When the sensor does not answer.
    """
    try:
        done = subprocess.run(["cat", path], capture_output=True, text=True, timeout=LIGHT_TIMEOUT_S, check=True)
        return float(done.stdout)
    except (subprocess.SubprocessError, ValueError) as exc:
        raise OSError(f"light sensor: {exc}") from exc


def percent_for_light(light: float, curve: tuple[tuple[float, float], ...]) -> float:
    """Return the brightness for a light level, between the points ``(light, percent)`` of ``curve``."""
    low_light, low_percent = curve[0]
    for high_light, high_percent in curve:
        if light <= high_light:
            if high_light == low_light:
                return high_percent
            share = max(0.0, (light - low_light) / (high_light - low_light))
            return low_percent + share * (high_percent - low_percent)
        low_light, low_percent = high_light, high_percent
    return low_percent
