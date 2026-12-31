import json
from urllib.parse import parse_qs, urlsplit

import pytest
from PySide6.QtCore import QBuffer, Qt
from PySide6.QtGui import QImage

from pi_temp_humid import gui, onair
from pi_temp_humid.player import STATIONS

RADIOEINS, SWR3, CHILLHOP = STATIONS[0], STATIONS[1], STATIONS[3]


def _song(artist, title, cover):
    return {"artistName": artist, "trackName": title, "artworkUrl100": f"https://a.test/{cover}/100x100bb.jpg"}


@pytest.fixture
def web(monkeypatch):
    answers, asked = {}, []

    def get(url):
        asked.append(url)
        return next(answer for start, answer in answers.items() if url.startswith(start))

    monkeypatch.setattr(onair, "_get", get)
    answers["https://a.test/"] = b"picture"
    return answers, asked


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("DJ Shadow - Organ Donor ", ("DJ Shadow", "Organ Donor")),
        ("Scorpions - No One Like You | - SPOON ROCK", ("Scorpions", "No One Like You")),
        ("Eine Sendung mit Sven", None),
        ("", None),
    ],
)
def test_split_title(title, expected):
    assert onair.split_title(title) == expected


def test_cover_needs_artist_and_title(web):
    answers, asked = web
    songs = [
        _song("Someone Else", "Échame La Culpa", "wrong"),
        _song("Luis Fonsi & Demi Lovato", "Échame La Culpa (Remix)", "remix"),
        _song("Luis Fonsi & Demi Lovato", "Échame La Culpa", "right"),
    ]
    answers[onair.SEARCH_URL] = json.dumps({"results": songs}).encode()
    assert onair.fetch_onair("", "Luis Fonsi feat. Demi Lovato - Echame la culpa") == onair.OnAir(b"picture")
    assert parse_qs(urlsplit(asked[0]).query)["term"] == ["luis fonsi echame la culpa"]
    assert asked[1] == "https://a.test/right/300x300bb.jpg"
    assert onair.fetch_onair("", "Luis Fonsi - Another Song") is None


def test_fluxfm_and_radioeins(web):
    answers, _asked = web
    info = {"trackInfo": {"title": "Hammock", "artistCredits": "L.Dre", "artwork": "https://a.test/1"}}
    answers["https://fluxmusic"] = json.dumps(info).encode()
    assert onair.fetch_onair("fluxfm:chillhop", "ChillHop") == onair.OnAir(b"picture", "L.Dre - Hammock")
    del info["trackInfo"]["artwork"]
    answers["https://fluxmusic"] = json.dumps(info).encode()
    answers[onair.SEARCH_URL] = json.dumps({"results": [_song("L.Dre", "Hammock", "2")]}).encode()
    assert onair.fetch_onair("fluxfm:chillhop", "ChillHop") == onair.OnAir(b"picture", "L.Dre - Hammock")
    answers["https://www.radioeins.de/pic.jpg/size=708x398.jpg"] = b"show"
    answers[onair.RADIOEINS_URL] = (
        b'<img src="/x/size=1x1.png"><div id="livestream_media"><img src="/pic.jpg/size=220x123.jpg">'
    )
    assert onair.fetch_onair("radioeins", "Eine Sendung") == onair.OnAir(b"show")


@pytest.fixture
def page(qapp, monkeypatch):
    from test_player import SilentPlayer

    monkeypatch.setenv("PI_TEMP_ONAIR", "1")
    monkeypatch.setattr(gui, "fetch_logo", lambda station: b"")
    player = SilentPlayer()
    view = gui.MusicView("", player)
    view.requests = []
    monkeypatch.setattr(view._onair_loader, "start", view.requests.append)
    view.resize(784, 468)
    yield view
    view.close()
    view.deleteLater()


def _on_air(view, station, title):
    view.player.play(station)
    view.player.playing, view.player.title = True, title
    view.player.changed.emit()


def test_song_picture_replaces_the_logo_until_the_next_song(page):
    logo, song = QImage(300, 300, QImage.Format_RGB888), QImage(300, 200, QImage.Format_RGB888)
    song.fill(Qt.red)
    page._station_covers = {SWR3: logo}
    _on_air(page, SWR3, "A - One")
    assert page.requests == []  # not while the page is hidden
    page.show()
    page._check_onair()
    page._check_onair()
    assert page.requests == [(SWR3, "A - One", 0)]
    assert page.cover_view.cover is logo
    page._on_onair(page.requests[0], onair.OnAir(b"x"), song)
    assert page.cover_view.cover is song
    assert page.grab().toImage().pixelColor(page._cover_rect().center().toPoint()) == Qt.red

    page.player.title = "B - Two"
    page.player.changed.emit()
    assert page.cover_view.cover is logo
    page._on_onair(page.requests[0], onair.OnAir(b"x"), song)  # too late
    assert page.cover_view.cover is logo
    page._on_onair(page.requests[1], None, None)
    assert page.cover_view.cover is logo

    page.player.title = "SWR3 Nachrichten"
    page.player.changed.emit()
    assert len(page.requests) == 2


def test_fluxfm_is_polled_and_names_the_song(page, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: clock[0])
    page.show()
    _on_air(page, CHILLHOP, "ChillHop")
    page._on_onair(page.requests[-1], onair.OnAir(b"", "L.Dre - Hammock"), None)
    assert page._status() == ("Chillhop", "L.Dre - Hammock")
    assert page.cover_view.title == "L.Dre - Hammock"
    page._check_onair()
    assert len(page.requests) == 1
    clock[0] += page.ONAIR_POLL_S
    page._check_onair()
    assert len(page.requests) == 2
    assert page._status() == ("Chillhop", "L.Dre - Hammock")  # kept until the answer arrives


def test_lookup_goes_on_while_the_clock_shows_the_picture(page):
    button = gui.MusicButton()
    page.clock_button = button
    _on_air(page, SWR3, "A - One")
    assert page._onair_timer.isActive()
    assert page.requests == []
    button.show()
    page._check_onair()
    assert len(page.requests) == 1
    page.player.stop()
    assert not page._onair_timer.isActive()
    button.close()


def test_loader_survives_errors(qapp, monkeypatch):
    picture = QImage(4, 4, QImage.Format_RGB888)
    buffer = QBuffer()
    buffer.open(QBuffer.WriteOnly)
    picture.save(buffer, "PNG")
    results = []
    loader = gui.OnAirLoader()
    loader.finished.connect(lambda *result: results.append(result))
    monkeypatch.setattr(gui, "fetch_onair", lambda *args: onair.OnAir(bytes(buffer.data())))
    loader._run((RADIOEINS, "A - B", 0))
    assert results[-1][2].size() == picture.size()

    def broken(*args):
        raise OSError("offline")

    monkeypatch.setattr(gui, "fetch_onair", broken)
    loader._run((RADIOEINS, "A - B", 0))
    assert results[-1][1:] == (None, None)
