"""Internet radio and Plex music on a Bluetooth speaker, played by mpv through BlueALSA.

Needs the Debian packages ``mpv``, ``bluez-alsa-utils`` and
``libasound2-plugin-bluez``, and a speaker that is already paired. Nothing is
started before the first station is chosen.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtNetwork import QLocalSocket

from pi_temp_humid.plex import Collection, Track

DEFAULT_SPEAKER = "EB:82:FC:04:AC:0B"
# Loudest level of the speaker channel (0-127); the volume slider works below it.
DEFAULT_SPEAKER_LIMIT = 90
START_VOLUME = 50
# what remains of the volume while the phone rings
QUIET_SHARE = 0.25
# After stopping, leave the speaker to other devices.
RELEASE_MS = 60 * 1000
CONNECT_TIMEOUT_S = 20
CHANNEL_TIMEOUT_S = 5
SOCKET_RETRY_MS = 100
SOCKET_TRIES = 100


@dataclass(frozen=True)
class Station:
    """An internet radio station."""

    name: str
    url: str
    color: str
    logo: str
    crop: bool = True  # fill the button with the logo's middle; False shows all of it
    label: bool = False  # the logo does not say the name
    onair: str = ""  # where the picture of the song comes from, see onair.fetch_onair()


STATIONS = (
    Station(
        "radioeins",
        "https://dispatcher.rndfnk.com/rbb/radioeins/live/mp3/mid",
        "#e2574c",
        "https://cdn-profiles.tunein.com/s25111/images/logog.png",
        onair="radioeins",
    ),
    Station(
        "SWR3",
        "https://liveradio.swr.de/sw282p3/swr3/play.mp3",
        "#f0b35a",
        "https://cdn-profiles.tunein.com/s24896/images/logog.png",
    ),
    Station(
        "Couleur 3",
        "https://stream.srg-ssr.ch/m/couleur3/mp3_128",
        "#c77dff",
        "https://cdn-profiles.tunein.com/s15474/images/logog.png",
    ),
    Station(
        "Chillhop",
        "https://streams.fluxfm.de/Chillhop/mp3-128",
        "#4fc3a1",
        "https://cdn-profiles.tunein.com/s268754/images/logog.png",
        onair="fluxfm:chillhop",
    ),
    Station(
        "SpoonRadio",
        "https://spoonradio.ice.infomaniak.ch/spoonradio-hd.mp3",
        "#65a6ff",
        "https://cdn-profiles.tunein.com/s108673/images/logog.png",
        crop=False,
    ),
    Station(
        "Radio Paradise",
        "https://stream.radioparadise.com/mp3-192",
        "#8bc34a",
        "https://is1-ssl.mzstatic.com/image/thumb/Purple211/v4/e1/d9/98/e1d99898-44cd-ca7c-da33-d2f06e5b4285/"
        "AppIcon-0-0-1x_U007epad-0-1-85-220.png/512x512bb.jpg",
        label=True,
    ),
)


def fetch_logo(station: Station) -> bytes:
    """Download the logo of ``station``."""
    request = Request(station.logo, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=15) as response:
        return response.read()


def cache_dir() -> Path:
    """Return the directory for downloads that are kept."""
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pi_temp_humid"


def logo_file(station: Station) -> Path:
    """Return where the logo of ``station`` is kept after the first download."""
    return cache_dir() / f"{station.name}.img"


class SpeakerError(Exception):
    """The speaker cannot be used; the message is shown on the screen."""


def _run(*command: str, timeout: float = 10) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False).stdout
    except FileNotFoundError as exc:
        raise SpeakerError(f"{command[0]} n'est pas installé") from exc
    except subprocess.TimeoutExpired:
        return ""


def _is_connected(address: str) -> bool:
    return "Connected: yes" in _run("bluetoothctl", "info", address)


def _channel(address: str) -> str | None:
    """Return the BlueALSA path of the speaker's music channel, or None."""
    device = f"dev_{address.replace(':', '_')}/a2dpsrc/sink"
    return next((line for line in _run("bluealsa-cli", "list-pcms").split() if line.endswith(device)), None)


def prepare_speaker(address: str, limit: int) -> None:
    """Connect the speaker and limit its volume before anything plays.

    BlueALSA starts a new speaker at full volume, so a limit that cannot be
    confirmed counts as an error.

    :param address: Bluetooth address of the paired speaker.
    :type address: str
    :param limit: Volume of the speaker channel, 0-127.
    :type limit: int
    :raises SpeakerError: When the speaker cannot be reached or limited.
    """
    if not _is_connected(address):
        _run("bluetoothctl", "connect", address, timeout=CONNECT_TIMEOUT_S)
        if not _is_connected(address):
            raise SpeakerError("Enceinte introuvable : allumée ? déjà utilisée ?")
    deadline = time.monotonic() + CHANNEL_TIMEOUT_S
    while (channel := _channel(address)) is None:
        if time.monotonic() > deadline:
            raise SpeakerError("L'enceinte n'accepte pas la musique")
        time.sleep(0.3)
    _run("bluealsa-cli", "volume", channel, str(limit))
    if f"Volume: L: {limit} R: {limit}" not in _run("bluealsa-cli", "info", channel):
        raise SpeakerError("Volume de l'enceinte non réglable")


def release_speaker(address: str) -> None:
    """Disconnect the speaker so that another device can use it."""
    _run("bluetoothctl", "disconnect", address)


class Player(QObject):
    """Play one station, album or playlist at a time; `changed` tells when anything shown has changed."""

    changed = Signal()
    _prepared = Signal(int, str, object)

    def __init__(self, address: str, limit: int, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.address = address
        self.limit = max(0, min(127, limit))
        self.volume = START_VOLUME
        self._quiet = False
        self.source: Station | Collection | None = None
        self.tracks: tuple[Track, ...] = ()  # of an album or playlist
        self.position = 0
        self.title = ""
        self.error = ""
        self.playing = False  # sound is really coming out
        self._request = 0
        # one connect or disconnect at a time
        self._speaker_lock = threading.Lock()
        self._folder: str | None = None
        self._process: QProcess | None = None
        self._tries = 0
        self._buffer = b""
        self._socket = QLocalSocket(self)
        self._socket.connected.connect(self._on_socket)
        self._socket.readyRead.connect(self._on_data)
        self._retry_timer = QTimer(self, singleShot=True, interval=SOCKET_RETRY_MS, timeout=self._connect_socket)
        self._release_timer = QTimer(self, singleShot=True, interval=RELEASE_MS, timeout=self._release)
        self._prepared.connect(self._on_prepared)

    # -- Controls -------------------------------------------------------------
    def play(self, source: Station | Collection, load_tracks: Callable[[], tuple[Track, ...]] | None = None) -> None:
        """Play ``source`` as soon as the speaker is ready.

        :param source: What to play.
        :type source: Station | Collection
        :param load_tracks: Returns the tracks of an album or playlist; called in a thread.
        :type load_tracks: Callable[[], tuple[Track, ...]] | None
        """
        self._release_timer.stop()
        self._request += 1
        self.source, self.title, self.error, self.playing = source, "", "", False
        self.tracks, self.position = (), 0
        threading.Thread(target=self._prepare, args=(self._request, load_tracks), daemon=True).start()
        self.changed.emit()

    @property
    def track(self) -> Track | None:
        """The current track of an album or playlist."""
        return self.tracks[self.position] if self.position < len(self.tracks) else None

    def skip(self, step: int) -> None:
        """Go to the next (1) or previous (-1) track."""
        if 0 <= self.position + step < len(self.tracks):
            self._send("playlist-next" if step > 0 else "playlist-prev")

    def stop(self) -> None:
        """Stop playing, and let go of the speaker a little later."""
        self._finish("")

    def set_volume(self, volume: int) -> None:
        self.volume = max(0, min(100, volume))
        self._send_volume()
        self.changed.emit()

    def set_quiet(self, quiet: bool) -> None:
        """Play much softer for a while, for example during a call; the chosen volume stays."""
        self._quiet = quiet
        self._send_volume()

    def _send_volume(self) -> None:
        self._send("set_property", "volume", round(self.volume * QUIET_SHARE) if self._quiet else self.volume)

    def shutdown(self) -> None:
        """End mpv and remove its socket."""
        self._request += 1
        self.source = None
        self._socket.abort()
        if self._process is not None:
            self._process.finished.disconnect()
            self._process.terminate()
            if not self._process.waitForFinished(2000):
                self._process.kill()
                self._process.waitForFinished(1000)
            self._process = None
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
            self._folder = None

    def _finish(self, error: str) -> None:
        self._request += 1
        self._send("stop")
        self.source, self.title, self.error, self.playing = None, "", error, False
        self.tracks, self.position = (), 0
        self._release_timer.start()
        self.changed.emit()

    # -- Speaker --------------------------------------------------------------
    def _prepare(self, request: int, load_tracks: Callable[[], tuple[Track, ...]] | None) -> None:
        error, tracks = "", ()
        try:
            with self._speaker_lock:
                # a newer choice does its own check
                if request == self._request:
                    prepare_speaker(self.address, self.limit)
            if load_tracks is not None and not (tracks := load_tracks()):
                error = "Aucun titre à jouer"
        except (OSError, ValueError) as exc:
            print(f"Plex: {exc}", file=sys.stderr)
            error = "Plex ne répond pas"
        except Exception as exc:
            # Thread boundary: the page must not wait for an answer forever.
            error = str(exc) or type(exc).__name__
        self._prepared.emit(request, error, tracks)

    def _on_prepared(self, request: int, error: str, tracks: tuple[Track, ...] = ()) -> None:
        if request != self._request:
            return
        self.tracks = tracks
        if error:
            self._finish(error)
        elif self._socket.state() == QLocalSocket.ConnectedState:
            self._load()
        else:
            self._start_mpv()

    def _release(self) -> None:
        def run(request: int) -> None:
            with self._speaker_lock:
                if request == self._request:
                    release_speaker(self.address)

        threading.Thread(target=run, args=(self._request,), daemon=True).start()

    # -- mpv ------------------------------------------------------------------
    def _start_mpv(self) -> None:
        if self._process is None:
            self._folder = self._folder or tempfile.mkdtemp(prefix="pi_temp_humid-")
            self._process = QProcess(self)
            self._process.setStandardOutputFile(QProcess.nullDevice())
            self._process.setStandardErrorFile(QProcess.nullDevice())
            self._process.finished.connect(self._on_mpv_gone)
            self._process.errorOccurred.connect(self._on_mpv_error)
            options = [
                "--no-config",
                "--idle",
                "--no-video",
                "--no-terminal",
                "--ytdl=no",
                "--load-scripts=no",
                "--osc=no",
                "--ao=alsa",
                "--volume-max=100",
                "--demuxer-max-bytes=4MiB",
                # with no back buffer at all, mpv never reports the song titles
                "--demuxer-max-back-bytes=1MiB",
                "--network-timeout=15",
                "--stream-lavf-o=reconnect=1,reconnect_streamed=1,reconnect_delay_max=20",
            ]
            options += [
                f"--audio-device=alsa/bluealsa:DEV={self.address},PROFILE=a2dp",
                f"--volume={self.volume}",
                f"--input-ipc-server={self._socket_path()}",
            ]
            self._process.start("mpv", options)
        self._tries = 0
        self._connect_socket()

    def _socket_path(self) -> str:
        return os.path.join(self._folder, "mpv.sock")

    def _connect_socket(self) -> None:
        """Connect to mpv, which needs a moment to open its socket."""
        if self._process is None or self._socket.state() != QLocalSocket.UnconnectedState:
            return
        if self._tries >= SOCKET_TRIES:
            self._finish("Le lecteur ne répond pas")
            return
        self._tries += 1
        self._retry_timer.start()
        self._socket.connectToServer(self._socket_path())

    def _on_socket(self) -> None:
        self._retry_timer.stop()
        self._buffer = b""
        for index, name in enumerate(("core-idle", "metadata", "playlist-pos"), start=1):
            self._send("observe_property", index, name)
        self._load()

    def _load(self) -> None:
        if self.source is not None:
            self._send_volume()
            first, *others = [track.url for track in self.tracks] or [self.source.url]
            self._send("loadfile", first)
            for url in others:
                self._send("loadfile", url, "append")

    def _send(self, *command: object) -> None:
        if self._socket.state() == QLocalSocket.ConnectedState:
            self._socket.write(json.dumps({"command": command}).encode() + b"\n")

    def _on_data(self) -> None:
        *lines, self._buffer = (self._buffer + self._socket.readAll().data()).split(b"\n")
        for line in lines:
            self._on_message(json.loads(line.decode("utf-8", "replace")))

    def _on_message(self, message: dict) -> None:
        if self.source is None:
            return
        event = message.get("event")
        if event == "end-file" and (reason := message.get("reason")) in ("error", "eof"):
            if not self.tracks:
                self._finish("Radio ou enceinte interrompue")
            elif self.position == len(self.tracks) - 1:
                self._finish("" if reason == "eof" else "Musique ou enceinte interrompue")
        elif event == "property-change":
            data = message.get("data")
            match message.get("name"):
                case "core-idle":
                    self.playing = data is False
                case "playlist-pos":
                    if data is not None and data >= 0:
                        self.position = data
                case "metadata" if not self.tracks:
                    self.title = ((data or {}).get("icy-title") or "").strip(" -")
            self.changed.emit()

    def _on_mpv_gone(self) -> None:
        self._process = None
        self._socket.abort()
        if self.source is not None:
            self._finish("Le lecteur s'est arrêté")

    def _on_mpv_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.FailedToStart:
            self._process = None
            self._finish("mpv n'est pas installé")
