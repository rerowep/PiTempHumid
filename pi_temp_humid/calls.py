"""Phone calls reported by ``packaging/calls/call-events`` beside a callblocker.

Nothing here uses Qt, so listening can run in a thread and is easy to test.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from urllib.request import urlopen

# the service sends something every 30 seconds
SILENCE_S = 75
# An older call is only listed: it no longer rings.
RINGING_S = 20


@dataclass(frozen=True)
class Call:
    time: datetime
    number: str
    name: str
    blocked: bool

    @property
    def caller(self) -> str:
        """Name of the caller, or else the number."""
        return self.name or self.number


def format_number(number: str) -> str:
    """Return a number as it is usually written, Swiss ones in the national form."""
    if number == "anonymous":
        return "Numéro masqué"
    if match := re.fullmatch(r"\+41(\d\d)(\d{3})(\d\d)(\d\d)", number):
        return "0" + " ".join(match.groups())
    return number


def listen(url: str) -> Iterator[tuple[Call, bool]]:
    """Yield the latest calls and then each new one, with whether it is ringing now.

    :param url: Address of the service, such as ``http://192.168.1.5:8089/calls``.
    :type url: str
    :returns: Calls, oldest first; ends when the service does.
    :rtype: Iterator[tuple[Call, bool]]
    :raises OSError: When the service cannot be reached or falls silent.
    """
    with urlopen(url, timeout=SILENCE_S) as stream:
        for line in stream:
            if line.startswith(b"data:"):
                call = json.loads(line[5:])
                when = datetime.fromtimestamp(call["time"])
                number = format_number(call["number"])
                yield Call(when, number, call["name"], call["blocked"]), call["age"] < RINGING_S
