"""Display backlight brightness through ``/sys/class/backlight``.

The official Raspberry Pi touch display can show up twice (``rpi_backlight``
from the firmware overlay and ``10-0045`` on I2C); brightness is written to
every device found. The files are group-writable for ``video``, so no root
is needed. ``bl_power`` (fully off) is root-only and left alone.
"""

from __future__ import annotations

import sys
from pathlib import Path

SYSFS_BACKLIGHT = Path("/sys/class/backlight")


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
