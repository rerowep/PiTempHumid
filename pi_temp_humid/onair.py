"""Picture of what a radio station plays right now: the song's cover or the show.

Nothing uses Qt; the calls block, so use a thread.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen

TIMEOUT_S = 10
SEARCH_URL = "https://itunes.apple.com/search"
FLUXFM_URL = "https://fluxmusic.api.radiosphere.io/channels/{channel}/current-track"
RADIOEINS_URL = "https://www.radioeins.de/livestream/"
PICTURE_SIZE = 300


@dataclass(frozen=True)
class OnAir:
    """What is on air; ``text`` is empty if the stream's own title is as good."""

    image: bytes
    text: str = ""


def _get(url: str) -> bytes:
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=TIMEOUT_S) as response:
        return response.read()


def split_title(title: str) -> tuple[str, str] | None:
    """Split "artist - title" of a stream; None for a show or an advert."""
    artist, dash, song = title.split(" | ")[0].partition(" - ")
    artist, song = artist.strip(), song.strip()
    return (artist, song) if dash and artist and song else None


def _plain(text: str) -> str:
    """Reduce a name to lower case words without accents, brackets and guests."""
    text = unicodedata.normalize("NFKD", text).casefold()
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"\(.*?\)|\[.*?\]", " ", text)
    text = re.sub(r"\b(feat|ft|featuring)\b.*", " ", text)
    return " ".join(re.findall(r"\w+", text))


def _same(wanted: str, found: str) -> bool:
    """Tell whether one name is the other, or its beginning up to a whole word."""
    wanted, found = _plain(wanted), _plain(found)
    return bool(wanted and found) and (f"{found} ".startswith(f"{wanted} ") or f"{wanted} ".startswith(f"{found} "))


def find_cover(artist: str, song: str) -> str:
    """Return the address of the cover of a song from Apple's public search.

    :param artist: Artist as sent by the station.
    :type artist: str
    :param song: Title of the song.
    :type song: str
    :returns: Address of the picture, empty if no result has this artist and title.
    :rtype: str
    """
    query = {
        "term": f"{_plain(artist)} {_plain(song)}",
        "media": "music",
        "entity": "song",
        "limit": 10,
        "country": "CH",
    }
    results = json.loads(_get(f"{SEARCH_URL}?{urlencode(query)}")).get("results", [])
    matches = [
        item
        for item in results
        if item.get("artworkUrl100")
        and _same(artist, item.get("artistName", ""))
        and _same(song, item.get("trackName", ""))
    ]
    if not matches:
        return ""
    # remixes and live versions have longer names
    best = min(matches, key=lambda item: len(item["trackName"]))
    return best["artworkUrl100"].replace("100x100bb", f"{PICTURE_SIZE}x{PICTURE_SIZE}bb")


def _radioeins_show() -> str:
    page = _get(RADIOEINS_URL).decode("utf-8", "replace")
    media = page.partition('id="livestream_media"')[2]
    found = re.search(r'src="([^"]+/size=)\d+x\d+(\.\w+)"', media)
    return urljoin(RADIOEINS_URL, f"{found[1]}708x398{found[2]}") if found else ""


def fetch_onair(source: str, title: str) -> OnAir | None:
    """Return the picture of the song or show that is on air.

    :param source: ``Station.onair``: "fluxfm:<channel>", "radioeins" or empty.
    :type source: str
    :param title: Title sent in the stream.
    :type title: str
    :returns: The picture, or None if there is none.
    :rtype: OnAir | None
    :raises OSError: On network errors.
    :raises ValueError: On an unexpected response.
    """
    url = text = ""
    if source.startswith("fluxfm:"):
        info = json.loads(_get(FLUXFM_URL.format(channel=source.partition(":")[2]))).get("trackInfo") or {}
        url = info.get("artwork") or ""
        text = " - ".join(filter(None, (info.get("artistCredits"), info.get("title"))))
    if not url and (names := split_title(text or title)) is not None:
        url = find_cover(*names)
    if not url and source == "radioeins":
        url = _radioeins_show()
    if not (url or text):
        return None
    return OnAir(_get(url) if url else b"", text)
