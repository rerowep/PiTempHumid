"""Age of the backups of the computers at home.

Nothing here uses Qt, so it is easy to test.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

# the backups are weekly; one more day for a run that had to be repeated
OVERDUE = timedelta(days=8)


def find_overdue(directory: str, now: datetime) -> list[tuple[str, int]]:
    """Return the computers without a recent backup, with the age of the last one in days.

    :param directory: Folder with a file for each computer, named after it, that holds the date
        and time of its last backup in ISO format with the time zone.
    :type directory: str
    :param now: Current time, with a time zone.
    :type now: datetime
    :returns: Names and ages, oldest backup first.
    :rtype: list[tuple[str, int]]
    :raises OSError: When the folder or a file cannot be read.
    :raises ValueError: When a file holds no date.
    """
    ages = {path.name: now - datetime.fromisoformat(path.read_text().strip()) for path in Path(directory).iterdir()}
    late = sorted(((age, name) for name, age in ages.items() if age > OVERDUE), reverse=True)
    return [(name, age.days) for age, name in late]
