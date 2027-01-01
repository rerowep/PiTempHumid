"""Music library of a Plex server: linking, playlists, albums, covers and tracks."""

from __future__ import annotations

import json
import os
import random
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PLEX_TV = "https://plex.tv/api/v2"
PRODUCT = "PiTempHumid"
TIMEOUT_S = 10
MAX_TRACKS = 500
# A longer smart playlist is sampled in blocks from all over it.
SAMPLE_TRACKS = 50
RECENT_ALBUMS = 60
TYPE_ALBUM = 9


class NotLinkedError(Exception):
    """The server does not know us (any more); a new code is needed."""


@dataclass(frozen=True)
class Collection:
    """An album or playlist."""

    key: str
    name: str
    artist: str
    thumb: str
    is_playlist: bool = False
    size: int = 0  # number of tracks of a playlist
    shuffle: bool = False

    @property
    def sort_key(self) -> str:
        """Artist without accents, capitals and a leading "The"."""
        plain = unicodedata.normalize("NFKD", self.artist)
        plain = "".join(char for char in plain if not unicodedata.combining(char)).casefold()
        return plain.removeprefix("the ").strip()

    @property
    def letter(self) -> str:
        first = self.sort_key[:1].upper()
        return first if "A" <= first <= "Z" else "#"


@dataclass(frozen=True)
class Track:
    """One title and the address it is played from."""

    title: str
    artist: str
    url: str
    album: str = ""
    thumb: str = ""


def default_settings() -> Path:
    """Return the file that keeps the link to the Plex account."""
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "pi_temp_humid" / "plex.json"


class Plex:
    """Read the music library of one server; the calls block, so use a thread."""

    def __init__(self, server: str, settings: Path | None = None) -> None:
        self.server = server.rstrip("/")
        self._settings = settings or default_settings()
        try:
            saved = json.loads(self._settings.read_text())
        except (OSError, ValueError):
            saved = {}
        self._client = saved.get("client") or str(uuid.uuid4())
        self._token = saved.get("token", "")
        self._section = ""

    # -- Linking --------------------------------------------------------------
    @property
    def linked(self) -> bool:
        return bool(self._token)

    def request_code(self) -> tuple[int, str]:
        """Ask for a code to be entered on plex.tv/link.

        :returns: The id to ask for the result with, and the code.
        :rtype: tuple[int, str]
        """
        answer = json.loads(self._fetch(f"{PLEX_TV}/pins", method="POST"))
        return answer["id"], answer["code"]

    def check_code(self, pin: int) -> bool:
        """Tell whether the code was entered; if so, the link is saved."""
        token = json.loads(self._fetch(f"{PLEX_TV}/pins/{pin}")).get("authToken")
        if not token:
            return False
        self._token = token
        self._save()
        return True

    def _save(self) -> None:
        self._settings.parent.mkdir(parents=True, exist_ok=True)
        # readable by the owner only from the start, as it holds the access token
        self._settings.unlink(missing_ok=True)
        with os.fdopen(os.open(self._settings, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump({"client": self._client, "token": self._token}, file)

    # -- Library --------------------------------------------------------------
    def playlists(self) -> list[Collection]:
        """Return the playlists that are not empty, the smart ones last; those play in random order."""
        found = [
            Collection(
                item["ratingKey"],
                item["title"],
                "",
                item.get("composite", ""),
                is_playlist=True,
                size=item["leafCount"],
                shuffle=bool(item.get("smart")),
            )
            for item in self._items("/playlists", playlistType="audio")
            if item.get("leafCount")
        ]
        return sorted(found, key=lambda playlist: playlist.shuffle)

    def recent(self) -> list[Collection]:
        """Return the albums added last, newest first."""
        return self._albums(
            sort="addedAt:desc", **{"X-Plex-Container-Start": 0, "X-Plex-Container-Size": RECENT_ALBUMS}
        )

    def albums(self) -> list[Collection]:
        """Return all albums by artist; names that do not start with a letter come first."""
        return sorted(self._albums(), key=lambda album: (album.letter != "#", album.sort_key, album.name.casefold()))

    def tracks(self, collection: Collection) -> tuple[Track, ...]:
        """Return the tracks to play, at most ``MAX_TRACKS``."""
        kind = "playlists" if collection.is_playlist else "library/metadata"
        end = "items" if collection.is_playlist else "children"
        blocks = [(0, MAX_TRACKS)]
        if collection.shuffle and collection.size > MAX_TRACKS:
            starts = range(0, collection.size, SAMPLE_TRACKS)
            blocks = [(start, SAMPLE_TRACKS) for start in random.sample(starts, MAX_TRACKS // SAMPLE_TRACKS)]
        tracks = []
        for start, size in blocks:
            window = {"X-Plex-Container-Start": start, "X-Plex-Container-Size": size}
            for item in self._items(f"/{kind}/{collection.key}/{end}", **window):
                try:
                    path = item["Media"][0]["Part"][0]["key"]
                except (KeyError, IndexError):
                    continue
                artist = item.get("originalTitle") or item.get("grandparentTitle", "")
                thumb = item.get("parentThumb") or item.get("thumb", "")
                album = item.get("parentTitle", "")
                tracks.append(Track(item.get("title", ""), artist, self._address(path), album, thumb))
        if collection.shuffle:
            random.shuffle(tracks)
        return tuple(tracks)

    def cover(self, item: Collection | Track, size: int) -> bytes:
        """Return the cover as an image of about ``size`` pixels, empty if there is none."""
        if not item.thumb:
            return b""
        path = "/photo/:/transcode"
        return self._fetch(self._address(path, url=item.thumb, width=size, height=size, minSize=1))

    def _albums(self, **params: object) -> list[Collection]:
        if not self._section:
            sections = self._items("/library/sections", name="Directory")
            self._section = next((item["key"] for item in sections if item.get("type") == "artist"), "")
        if not self._section:
            return []
        items = self._items(f"/library/sections/{self._section}/all", type=TYPE_ALBUM, **params)
        return [
            Collection(item["ratingKey"], item["title"], item.get("parentTitle", ""), item.get("thumb", ""))
            for item in items
        ]

    def _items(self, path: str, name: str = "Metadata", **params: object) -> list[dict]:
        answer = json.loads(self._fetch(self._address(path, **params)))
        return answer["MediaContainer"].get(name, [])

    # -- HTTP -----------------------------------------------------------------
    def _address(self, path: str, **params: object) -> str:
        return f"{self.server}{path}?{urlencode({**params, 'X-Plex-Token': self._token})}"

    def _fetch(self, url: str, method: str = "GET") -> bytes:
        headers = {
            "Accept": "application/json",
            "X-Plex-Product": PRODUCT,
            "X-Plex-Client-Identifier": self._client,
        }
        try:
            with urlopen(Request(url, headers=headers, method=method), timeout=TIMEOUT_S) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code == 401:
                # the saved link stays on disk until a new one replaces it
                self._token = ""
                raise NotLinkedError from exc
            raise
