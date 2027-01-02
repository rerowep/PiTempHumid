import json
import stat
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest

from pi_temp_humid import gui, plex
from pi_temp_humid.player import STATIONS, BluetoothSpeaker, Player
from pi_temp_humid.plex import Collection, NotLinkedError, Plex, Track

SERVER = "http://plex.test:32400"
ALBUMS = [Collection(str(i), f"Album {i}", artist, "") for i, artist in enumerate(["10cc", "Air", "Björk"] * 10)]
GENRES = [Collection(f"g{i}", name, "", "", "genre", i, shuffle=True) for i, name in enumerate(["Jazz", "Rock"], 1)]
TRACKS = (
    Track("One", "Air", "u1", "Moon Safari", "/t/a"),
    Track("Two", "Air", "u2", "Moon Safari", "/t/a"),
    Track("Three", "Air", "u3", "Talkie Walkie", "/t/b"),
)


class FakeWeb:
    """Answer the requests of plex.py; paths not listed fail like an unknown page."""

    def __init__(self, answers):
        self.answers, self.urls = answers, []

    def __call__(self, request, timeout=0):
        self.urls.append(request.full_url)
        path = request.full_url.split("?")[0]
        answer = self.answers.get(path, 404)
        if isinstance(answer, int):
            raise HTTPError(path, answer, "error", {}, None)
        return BytesIO(answer if isinstance(answer, bytes) else json.dumps(answer).encode())


def _container(**content):
    return {"MediaContainer": content}


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb(
        {
            f"{plex.PLEX_TV}/pins": {"id": 7, "code": "ABCD"},
            f"{plex.PLEX_TV}/pins/7": {"authToken": None},
            f"{SERVER}/library/sections": _container(
                Directory=[{"key": "1", "type": "movie"}, {"key": "4", "type": "artist"}]
            ),
            f"{SERVER}/library/sections/4/all": _container(
                Metadata=[
                    {"ratingKey": "1", "title": "Post", "parentTitle": "Björk", "thumb": "/t/1"},
                    {"ratingKey": "2", "title": "Help!", "parentTitle": "The Beatles"},
                    {"ratingKey": "3", "title": "How Dare You!", "parentTitle": "10cc"},
                    {"ratingKey": "4", "title": "Debut", "parentTitle": "Björk"},
                ]
            ),
            f"{SERVER}/library/metadata/1/children": _container(
                Metadata=[
                    {"title": "Hyperballad", "grandparentTitle": "Björk", "Media": [{"Part": [{"key": "/p/1.flac"}]}]},
                    {"title": "Broken", "Media": []},
                ]
            ),
            f"{SERVER}/playlists": _container(),
        }
    )
    monkeypatch.setattr(plex, "urlopen", fake)
    return fake


def _linked(tmp_path):
    settings = tmp_path / "plex.json"
    settings.write_text(json.dumps({"client": "c", "token": "secret"}))
    return Plex(SERVER, settings)


def test_code_links_and_is_kept_private(web, tmp_path):
    settings = tmp_path / "new" / "plex.json"
    server = Plex(SERVER, settings)
    assert not server.linked
    assert server.request_code() == (7, "ABCD")
    assert not server.check_code(7)
    web.answers[f"{plex.PLEX_TV}/pins/7"] = {"authToken": "secret"}
    assert server.check_code(7)
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert Plex(SERVER, settings).linked
    # the token is only for the server
    assert not any("secret" in url for url in web.urls)


def test_albums_are_sorted_by_artist(web, tmp_path):
    albums = _linked(tmp_path).albums()
    assert [(album.artist, album.name) for album in albums] == [
        ("10cc", "How Dare You!"),
        ("The Beatles", "Help!"),
        ("Björk", "Debut"),
        ("Björk", "Post"),
    ]
    assert [album.letter for album in albums] == ["#", "B", "B", "B"]


def test_tracks_and_empty_playlists(web, tmp_path):
    server = _linked(tmp_path)
    (track,) = server.tracks(Collection("1", "Post", "Björk", ""))
    assert (track.title, track.artist) == ("Hyperballad", "Björk")
    assert track.url == f"{SERVER}/p/1.flac?X-Plex-Token=secret"
    assert server.playlists() == []


def test_refused_link_asks_for_a_new_code(web, tmp_path):
    server = _linked(tmp_path)
    web.answers[f"{SERVER}/playlists"] = 401
    with pytest.raises(NotLinkedError):
        server.playlists()
    assert not server.linked


class SilentPlayer(Player):
    def __init__(self):
        super().__init__(BluetoothSpeaker("AA:BB:CC:DD:EE:FF", 40))
        self.sent = []

    def _prepare(self, request, load_tracks):
        pass

    def _start_mpv(self):
        self._load()

    def _send(self, *command):
        self.sent.append(command)


@pytest.fixture
def silent(qapp):
    fake = SilentPlayer()
    yield fake
    fake._release_timer.stop()


def _play_album(player):
    player.play(ALBUMS[1], lambda: TRACKS)
    player._on_prepared(player._request, "", TRACKS)


def _position(player, value):
    player._on_message({"event": "property-change", "name": "playlist-pos", "data": value})


def test_album_plays_to_the_end(silent):
    _play_album(silent)
    assert silent.sent[-3:] == [("loadfile", "u1"), ("loadfile", "u2", "append"), ("loadfile", "u3", "append")]
    silent._on_message({"event": "end-file", "reason": "eof"})
    _position(silent, 1)
    assert silent.track == TRACKS[1]
    # mpv reports -1 before the first and after the last track
    _position(silent, -1)
    assert silent.track == TRACKS[1]
    _position(silent, 2)
    silent._on_message({"event": "end-file", "reason": "eof"})
    assert silent.source is None
    assert not silent.error


def test_skipping_stays_inside_the_album(silent):
    _play_album(silent)
    silent.sent.clear()
    silent.skip(-1)
    assert silent.sent == []
    silent.skip(1)
    assert silent.sent == [("playlist-next",)]


def test_radio_after_an_album_forgets_the_tracks(silent):
    _play_album(silent)
    silent.play(STATIONS[0])
    assert silent.track is None
    silent._on_prepared(silent._request, "")
    assert silent.sent[-1] == ("loadfile", STATIONS[0].url)


class FakeLoader(gui.PlexLoader):
    """Deliver the lists at once."""

    def __init__(self, *args):
        super().__init__(*args)
        self.asked = []

    def load(self, category):
        self.loaded.emit(category, {"albums": ALBUMS, "genres": GENRES}.get(category, ALBUMS[:3]))

    def load_genre(self, genre):
        self.loaded.emit(genre.key, ALBUMS[3:])

    def request_code(self):
        self.code_ready.emit(7, "ABCD")

    def check_code(self, pin):
        self.plex._token = "secret"
        self.code_checked.emit(pin, True)

    def load_cover(self, item, size):
        self.asked.append(item)


@pytest.fixture
def window(qapp, db_path, monkeypatch, silent, tmp_path):
    monkeypatch.setenv("PI_TEMP_PRUNE_ENABLED", "0")
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(gui, "fetch_logo", lambda station: b"")
    monkeypatch.setattr(gui, "PlexLoader", FakeLoader)
    reader = gui.SensorReader("fake", 0, simulate=True)
    win = gui.MainWindow(db_path=db_path, reader=reader, player=silent, plex=Plex(SERVER, tmp_path / "plex.json"))
    win.resize(784, 468)
    win.show()
    win.show_music()
    qapp.processEvents()
    yield win
    win.shutdown()
    win.close()
    win.deleteLater()


def _press(win, widget, pos):
    win._last_press = None
    win.on_user_activity(QPointF(widget.mapToGlobal(pos.toPoint())))
    win.on_user_release()


def _click(view, pos):
    QTest.mouseClick(view, Qt.LeftButton, Qt.NoModifier, pos.toPoint())


def test_linking_and_playing_from_the_page(window, silent):
    view = window.music_view
    _press(window, view, view._tab_rects()["plex"].center())
    grid = view.plex_view
    assert grid.isVisible()
    assert grid.code == "ABCD"
    view.grab()
    grid._check_code()
    assert not grid.code
    assert not grid._code_timer.isActive()
    assert grid.items() == ALBUMS[:3]

    window._last_press = None
    _click(grid, grid._cell_rect(1).center())
    assert silent.source == ALBUMS[1]
    silent._on_prepared(silent._request, "", TRACKS)
    view.grab()
    silent.sent.clear()
    _press(window, view, view._buttons()["next"].center())
    assert silent.sent == [("playlist-next",)]
    assert window.is_music_shown()
    _press(window, view, view._tab_rects()["radio"].center())
    assert not grid.isVisible()


def test_cover_of_the_current_track(window, silent):
    view = window.music_view
    loader = view.plex_view.loader
    loader.plex._token = "secret"
    view.set_mode("radio")
    assert view._cover_rect() is None
    _play_album(silent)
    _position(silent, 0)
    assert loader.asked == [TRACKS[0]]
    picture = QImage(300, 300, QImage.Format_RGB888)
    picture.fill(Qt.red)
    loader.cover_ready.emit(TRACKS[0], picture)
    assert view.grab().toImage().pixelColor(view._cover_rect().center().toPoint()) == Qt.red
    button = window.clock_widget.music_button
    assert button.picture == picture
    assert button.grab().toImage().pixelColor(button.rect().center()) == Qt.red
    assert view._slider_rect().width() > 200

    # the large cover opens over the stations, and closing it starts none of them
    source = silent.source
    _press(window, view, view._cover_rect().center())
    assert view.cover_view.isVisible()
    view.grab()
    window._last_press = None
    _click(view.cover_view, QPointF(400, 60))
    assert not view.cover_view.isVisible()
    assert silent.source == source

    # same album: nothing to load; the next one replaces the cover, a late answer is dropped
    _position(silent, 1)
    assert len(loader.asked) == 1
    _position(silent, 2)
    assert loader.asked[-1] == TRACKS[2]
    loader.cover_ready.emit(TRACKS[0], picture)
    assert view.cover_view.cover is None

    _press(window, view, view._cover_rect().center())
    silent.stop()
    assert not view.cover_view.isVisible()
    assert button.picture is None


def test_station_logo_and_cover_replace_each_other(window, silent):
    view = window.music_view
    picture = QImage(60, 60, QImage.Format_RGB888)
    picture.fill(Qt.blue)
    silent.play(STATIONS[0])
    assert view.cover_view.cover is None  # logos not loaded yet
    view._on_logos({STATIONS[0]: picture})
    center = view._cover_rect().center().toPoint()
    assert view.grab().toImage().pixelColor(center) == Qt.blue
    silent.title = "Air - Kelly Watch the Stars"
    _press(window, view, view._cover_rect().center())
    assert view.cover_view.isVisible()
    view.grab()

    _play_album(silent)
    assert view.cover_view.cover is None
    _position(silent, 0)
    view.plex_view.loader.cover_ready.emit(TRACKS[0], picture)
    assert view.cover_view.cover == picture
    silent.play(STATIONS[1])
    assert view.cover_view.cover is None
    _play_album(silent)
    _position(silent, 0)
    assert view.plex_view.loader.asked == [TRACKS[0], TRACKS[0]]


def test_albums_scroll_and_jump(window, silent):
    view = window.music_view
    grid = view.plex_view
    grid.loader.plex._token = "secret"
    view.set_mode("plex")
    _click(grid, grid._category_rects()["albums"].center())
    assert grid.items() == ALBUMS
    start = grid._cell_rect(1).center().toPoint()
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, start)
    for step in (20, 60, 100):
        QTest.mouseMove(grid, start - QPointF(0, step).toPoint())
    assert grid._scroll > 50
    QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, start - QPointF(0, 100).toPoint())
    # a drag scrolls and does not play
    assert silent.source is None
    grid._scroll_timer.stop()
    grid._scroll_to(1e9)
    assert grid._scroll == grid._max_scroll()
    rail = grid._rail_rect()
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPointF(rail.center().x(), 3).toPoint())
    assert grid._rail_letter == "#"
    assert grid._scroll == 0
    view.grab()
    QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, rail.center().toPoint())
    assert silent.source is None


def test_playlists_skip_empty_and_shuffle_smart_ones(web, tmp_path):
    server = _linked(tmp_path)
    web.answers[f"{SERVER}/playlists"] = _container(
        Metadata=[
            {"ratingKey": "1", "title": "Empty", "smart": True, "leafCount": 0},
            {"ratingKey": "2", "title": "Everything", "smart": True, "leafCount": 7520},
            {"ratingKey": "3", "title": "Mine", "smart": False, "leafCount": 2},
        ]
    )
    mine, everything = server.playlists()  # the smart one last
    assert (everything.shuffle, mine.shuffle) == (True, False)
    items = [{"title": str(i), "Media": [{"Part": [{"key": f"/p/{i}"}]}]} for i in range(50)]
    for key in "23":
        web.answers[f"{SERVER}/playlists/{key}/items"] = _container(Metadata=items)
    web.urls.clear()
    assert len(server.tracks(everything)) == plex.MAX_TRACKS
    # ten different places of the long list
    assert len(set(web.urls)) == 10
    assert [track.title for track in server.tracks(mine)] == [str(i) for i in range(50)]


def test_playlists_are_loaded_again_when_the_page_opens(qapp, silent):
    loads = []
    loader = type("Loader", (gui.PlexLoader,), {"load": lambda self, category: loads.append(category)})
    linked = type("Linked", (), {"linked": True})()
    view = gui.PlexView(loader(linked), silent)
    for category in ("playlists", "playlists", "albums", "albums"):
        view.show_category(category)
        view._on_loaded(category, [])
    assert loads == ["playlists", "playlists", "albums"]
    view.deleteLater()


def test_genres_are_collections_of_albums(web, tmp_path):
    server = _linked(tmp_path)
    web.answers[f"{SERVER}/library/sections/4/collections"] = _container(
        Metadata=[
            {"ratingKey": "8", "title": "Jazz", "subtype": "album", "childCount": 2, "thumb": "/c/8"},
            {"ratingKey": "9", "title": "Empty", "subtype": "album", "childCount": 0},
            {"ratingKey": "10", "title": "Singers", "subtype": "artist", "childCount": 3},
        ]
    )
    (jazz,) = server.genres()
    assert (jazz.name, jazz.kind, jazz.size, jazz.shuffle) == ("Jazz", "genre", 2, True)
    children = f"{SERVER}/library/collections/8/children"
    web.answers[children] = _container()
    assert server.genre_albums(jazz) == []
    web.urls.clear()
    # without albums the server would be asked for every track it has
    assert server.tracks(jazz) == ()
    assert [url.split("?")[0] for url in web.urls] == [children]

    albums = [
        {"ratingKey": "21", "title": "Post", "parentTitle": "Björk"},
        {"ratingKey": "22", "title": "A", "parentTitle": "Air"},
    ]
    web.answers[children] = _container(Metadata=albums)
    assert [album.name for album in server.genre_albums(jazz)] == ["A", "Post"]
    web.answers[f"{SERVER}/library/sections/4/all"] = _container(
        Metadata=[{"title": "One", "Media": [{"Part": [{"key": "/p/1"}]}]}, {"title": "Broken"}]
    )
    assert [track.title for track in server.tracks(jazz)] == ["One"]
    query = parse_qs(urlsplit(web.urls[-1]).query)
    assert query["album.id"] == ["22,21"]
    assert (query["type"], query["sort"], query["X-Plex-Container-Size"]) == (
        ["10"],
        ["random"],
        [str(plex.MAX_TRACKS)],
    )


def test_genre_opens_plays_and_goes_back(window, silent):
    view = window.music_view
    grid = view.plex_view
    grid.loader.plex._token = "secret"
    view.set_mode("plex")
    _click(grid, grid._category_rects()["genres"].center())
    assert grid.items() == GENRES
    view.grab()
    _click(grid, grid._cell_rect(1).center())
    # a genre opens and does not play
    assert (grid.genre, silent.source) == (GENRES[1], None)
    assert grid.items() == ALBUMS[3:]
    view.grab()

    grid._scroll_to(grid._row_height())
    # a cover scrolled under the head is not hit through it
    assert grid.item_at(QPointF(grid._cell_rect(5).center().x(), 20)) is None
    _click(grid, grid._head_rects()["shuffle"].center())
    assert silent.source == GENRES[1]
    view.grab()
    assert grid._cell_rect(4).top() == grid._grid_rect().top()
    _click(grid, grid._cell_rect(4).center())
    assert silent.source == ALBUMS[7]
    rail = grid._rail_rect()
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPointF(rail.center().x(), rail.top() + 3).toPoint())
    assert (grid._rail_letter, grid._scroll) == ("#", 0)
    QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, rail.center().toPoint())

    # an error keeps the genre, and the way back stays open
    grid._on_failed("timeout")
    _click(grid, grid._grid_rect().center())
    assert (grid.genre, grid.message) == (GENRES[1], "")
    grid._on_failed("timeout")
    _click(grid, grid._head_rects()["back"].center())
    assert (grid.genre, grid.message, grid.items()) == (None, "", GENRES)
    assert grid._grid_rect().top() == 0
