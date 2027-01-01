"""Phone calls reported by ``packaging/calls/call-events`` beside a callblocker.

Nothing here uses Qt, so listening can run in a thread and is easy to test.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from urllib.parse import urljoin
from urllib.request import Request, urlopen

# the service sends something every 30 seconds
SILENCE_S = 75
# An older call is only listed: it no longer rings.
RINGING_S = 20
# The Fritzbox gives the minute of a call, and its clock may differ a little.
SAME_CALL = (timedelta(seconds=-30), timedelta(seconds=90))


@dataclass(frozen=True)
class Call:
    time: datetime
    number: str
    name: str
    blocked: bool
    missed: bool = False
    message: str = ""  # length of the message on the answering machine

    @property
    def caller(self) -> str:
        """Name of the caller, or else the number."""
        return self.name or self.number


@dataclass(frozen=True)
class History:
    """Missed calls by their id, which grows from call to call, and the newest id seen."""

    missed: dict[int, Call]
    seen: int

    @property
    def unseen(self) -> tuple[int, int]:
        """Number of missed calls without a message, and of messages, since the last look."""
        new = [call for number, call in self.missed.items() if number > self.seen]
        messages = sum(bool(call.message) for call in new)
        return len(new) - messages, messages


def format_number(number: str) -> str:
    """Return a number as it is usually written, Swiss ones in the national form."""
    if number == "anonymous":
        return "Numéro masqué"
    number = re.sub(r"^00", "+", number)
    if match := re.fullmatch(r"(?:\+41|0)(\d\d)(\d{3})(\d\d)(\d\d)", number):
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


def fetch_history(url: str) -> History:
    """Ask the service for the missed calls and the messages on the answering machine.

    :param url: Address of the calls, as for :func:`listen`.
    :type url: str
    :returns: The missed calls of the last days.
    :rtype: History
    :raises OSError: When the service or its Fritzbox cannot be reached; an HTTP error 404 means
        that the service has no Fritzbox.
    """
    with urlopen(urljoin(url, "history"), timeout=45) as answer:
        data = json.load(answer)
    missed = {
        call["id"]: Call(
            datetime.fromtimestamp(call["time"]),
            format_number(call["number"]),
            call["name"],
            blocked=False,
            missed=True,
            message=call["message"],
        )
        for call in data["calls"]
    }
    return History(missed, data["seen"])


def send_seen(url: str, newest: int) -> None:
    """Tell the service, and so the other screens, up to which id the missed calls were seen."""
    with urlopen(Request(urljoin(url, "seen"), str(newest).encode(), method="POST"), timeout=15):
        pass


def merge(reported: Iterable[Call], missed: Iterable[Call]) -> list[Call]:
    """Mark the reported calls that were missed and add those that callblocker did not report.

    :param reported: Calls from callblocker.
    :type reported: Iterable[Call]
    :param missed: Missed calls from the Fritzbox.
    :type missed: Iterable[Call]
    :returns: All calls, newest first.
    :rtype: list[Call]
    """
    calls = list(reported)
    for call in missed:
        for index, other in enumerate(calls):
            is_same = other.number == call.number and SAME_CALL[0] <= other.time - call.time < SAME_CALL[1]
            if is_same and not other.missed:
                calls[index] = replace(other, name=other.name or call.name, missed=True, message=call.message)
                break
        else:
            calls.append(call)
    return sorted(calls, key=lambda item: item.time, reverse=True)
