import threading

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest

from pi_temp_humid import gui, player
from pi_temp_humid.player import (
    START_VOLUME,
    STATIONS,
    BluetoothSpeaker,
    OutputSpeaker,
    Player,
    SpeakerError,
    make_speaker,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"
CHANNEL = "/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsrc/sink"


class FakeSpeaker:
    """Answer the Bluetooth commands like a paired speaker."""

    def __init__(self, reachable=True, channel=True, adjustable=True):
        self.reachable, self.channel, self.adjustable = reachable, channel, adjustable
        self.connected = False
        self.volume = 127

    def run(self, *command, timeout=0):
        name, action = command[:2]
        if action == "connect":
            self.connected = self.reachable
        elif action == "disconnect":
            self.connected = False
        elif action == "list-pcms":
            return f"{CHANNEL}\n" if self.channel else ""
        elif action == "volume" and self.adjustable:
            self.volume = int(command[3])
        elif action == "info" and name == "bluealsa-cli":
            return f"Volume: L: {self.volume} R: {self.volume}\n"
        elif action == "info":
            return f"\tConnected: {'yes' if self.connected else 'no'}\n"
        return ""


class SilentPlayer(Player):
    """Record what would be sent to mpv; the speaker is ready at once."""

    speaker_error = ""

    def __init__(self):
        super().__init__(BluetoothSpeaker(ADDRESS, 40))
        self.sent = []

    def _prepare(self, request, load_tracks):
        pass

    def ready(self):
        self._on_prepared(self._request, self.speaker_error, device="speaker")

    def _start_mpv(self):
        self._load()

    def _send(self, *command):
        self.sent.append(command)


@pytest.fixture
def silent(qapp):
    fake = SilentPlayer()
    yield fake
    fake._release_timer.stop()


@pytest.fixture
def window(qapp, db_path, monkeypatch, silent, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.delenv("PI_TEMP_PLEX", raising=False)
    monkeypatch.setattr(gui, "fetch_logo", lambda station: b"")
    monkeypatch.setenv("PI_TEMP_PRUNE_ENABLED", "0")
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    win = gui.MainWindow(db_path=db_path, reader=gui.SensorReader("fake", 0, simulate=True), player=silent)
    win.resize(784, 468)
    win.show()
    qapp.processEvents()
    yield win
    win.shutdown()
    win.close()
    win.deleteLater()


def _tap(win, widget, pos):
    win._last_press = None
    win.on_user_activity(QPointF(widget.mapToGlobal(pos.toPoint())))
    win.on_user_release()


def test_speaker_is_connected_and_limited(monkeypatch):
    speaker = FakeSpeaker()
    monkeypatch.setattr(player, "_run", speaker.run)
    BluetoothSpeaker(ADDRESS, 40).prepare()
    assert speaker.connected
    assert speaker.volume == 40


@pytest.mark.parametrize("fault", ["reachable", "channel", "adjustable"])
def test_speaker_faults_are_reported(monkeypatch, fault):
    monkeypatch.setattr(player, "_run", FakeSpeaker(**{fault: False}).run)
    monkeypatch.setattr(player, "CHANNEL_TIMEOUT_S", 0)
    with pytest.raises(SpeakerError):
        BluetoothSpeaker(ADDRESS, 40).prepare()


class FakeOutputs:
    """Answer pactl like a sound server with one AirPlay speaker."""

    def __init__(self, names=("other", "raop_sink.Box.local.1024")):
        self.names = names
        self.volume = 100
        self.changed = threading.Event()

    def run(self, *command, timeout=0):
        if command[1] == "list":
            return "".join(f"{index}\t{name}\tPipeWire\n" for index, name in enumerate(self.names))
        assert command[2] == "raop_sink.Box.local.1024"
        if command[1] == "set-sink-volume":
            self.volume = int(command[3].rstrip("%"))
            self.changed.set()
        return f"Volume: front-left: 7864 /  {self.volume}% / -55.28 dB\n"


def test_output_is_found_and_its_own_volume_used(qapp, monkeypatch):
    outputs = FakeOutputs()
    monkeypatch.setattr(player, "_run", outputs.run)
    speaker = make_speaker("pulse:raop_sink.Box", 40)
    loud = Player(speaker, volume=30)
    assert speaker.prepare() == "pulse/raop_sink.Box.local.1024"
    assert outputs.volume == 12
    assert loud._mpv_volume == 100
    outputs.changed.clear()
    loud.set_volume(100)
    assert outputs.changed.wait(2)
    assert outputs.volume == 40


def test_output_that_stays_too_loud_is_refused(monkeypatch):
    outputs = FakeOutputs()
    monkeypatch.setattr(player, "_run", lambda *command: outputs.run(*command).replace("12%", "90%"))
    speaker = make_speaker("pulse:raop_sink.Box", 12)
    speaker.set_volume(100)
    with pytest.raises(SpeakerError):
        speaker.prepare()


def test_missing_output_is_reported(monkeypatch):
    monkeypatch.setattr(player, "_run", FakeOutputs(names=("other",)).run)
    monkeypatch.setattr(player, "OUTPUT_TIMEOUT_S", 0)
    with pytest.raises(SpeakerError):
        make_speaker("pulse:raop_sink.Box").prepare()


def test_kind_of_speaker_follows_the_setting():
    assert isinstance(make_speaker(ADDRESS), BluetoothSpeaker)
    assert make_speaker(ADDRESS).limit == player.DEFAULT_SPEAKER_LIMIT
    assert isinstance(make_speaker("pulse:x"), OutputSpeaker)
    assert make_speaker("pulse:x", 300).limit == 100


def test_nothing_plays_before_the_speaker_is_ready(silent):
    silent.play(STATIONS[0])
    assert not any(command[0] == "loadfile" for command in silent.sent)
    silent.ready()
    assert silent.sent == [
        ("set_property", "audio-device", "speaker"),
        ("set_property", "volume", START_VOLUME),
        ("loadfile", STATIONS[0].url),
    ]


def test_speaker_error_stops_and_is_shown(silent):
    silent.speaker_error = "Enceinte introuvable"
    silent.play(STATIONS[0])
    silent.ready()
    assert silent.source is None
    assert silent.error == "Enceinte introuvable"
    assert not any(command[0] == "loadfile" for command in silent.sent)


def test_stop_while_connecting_wins(silent):
    silent.play(STATIONS[0])
    request = silent._request
    silent.stop()
    silent._on_prepared(request, "")
    assert not any(command[0] == "loadfile" for command in silent.sent)
    assert silent._release_timer.isActive()


def test_choosing_again_keeps_the_speaker(silent):
    silent.play(STATIONS[0])
    silent.stop()
    silent.play(STATIONS[1])
    assert not silent._release_timer.isActive()


def test_mpv_messages(silent):
    silent.play(STATIONS[0])
    silent._on_message({"event": "property-change", "name": "core-idle", "data": False})
    silent._on_message({"event": "property-change", "name": "metadata", "data": {"icy-title": "Air - Venus"}})
    assert silent.playing
    assert silent.title == "Air - Venus"
    # changing stations ends the old stream with "stop"
    silent._on_message({"event": "end-file", "reason": "stop"})
    assert silent.source == STATIONS[0]
    silent._on_message({"event": "end-file", "reason": "error"})
    assert silent.source is None
    assert silent.error


def test_volume_stays_in_range(silent):
    silent.set_volume(500)
    assert silent.volume == 100
    silent.set_volume(-500)
    assert silent.volume == 0


def test_music_page_controls(window, silent):
    _tap(window, window.clock_widget.music_button, QPointF(20, 30))
    assert window.is_music_shown()
    view = window.music_view
    station, rect = view._station_rects()[4]
    _tap(window, view, rect.center())
    assert silent.source == station
    assert window.clock_widget.music_button.active
    slider = view._slider_rect()
    _tap(window, view, QPointF(slider.left() + slider.width() * 0.25, slider.center().y()))
    assert silent.volume == pytest.approx(25, abs=2)
    _tap(window, view, view._buttons()["stop"].center())
    assert silent.source is None
    assert not window.clock_widget.music_button.active
    # a near miss stays on the page, the header leads back to the clock
    _tap(window, view, QPointF(3, view.height() - 3))
    assert window.is_music_shown()
    _tap(window, view, QPointF(20, 20))
    assert window.is_clock_shown()


def test_music_tab_and_idle(window, silent):
    window.show_week()
    _tap(window, window.week_view, window.week_view._tab_rects()["radio"].center())
    assert window.is_music_shown()
    silent.play(STATIONS[0])
    window._on_idle()
    assert window.is_clock_shown()
    assert silent.source == STATIONS[0]


def test_music_button_ends_the_weather_row(window):
    face = window.clock_widget
    face.weather_strip.show()
    face._place_children()
    button, strip = face.music_button.geometry(), face.weather_strip.geometry()
    assert abs(button.top() - strip.top()) <= 1
    assert abs(button.height() - strip.height()) <= 1
    assert button.left() > strip.right()
    assert face.rect().contains(button)


def test_dragging_the_volume_slider(window, silent):
    window.show_music()
    view = window.music_view
    slider = view._slider_rect()
    y = slider.center().toPoint().y()
    window._last_press = None
    QTest.mousePress(view, Qt.LeftButton, pos=slider.center().toPoint())
    assert silent.volume == pytest.approx(50, abs=1)
    # past the end, and above the slider: the drag goes on until the release
    QTest.mouseMove(view, QPoint(view.width() - 1, y - 80))
    assert silent.volume == 100
    QTest.mouseMove(view, QPoint(5, y))
    assert silent.volume == 0
    QTest.mouseRelease(view, Qt.LeftButton, pos=QPoint(5, y))
    QTest.mouseMove(view, slider.center().toPoint())
    assert silent.volume == 0
    assert window.is_music_shown()


def test_logos_are_kept_and_fill_the_buttons(qapp, window, monkeypatch, tmp_path):
    from PySide6.QtCore import QBuffer
    from PySide6.QtGui import QColor, QImage

    picture = QImage(60, 60, QImage.Format_RGB888)
    picture.fill(QColor("#ff0000"))
    buffer = QBuffer()
    buffer.open(QBuffer.ReadWrite)
    picture.save(buffer, "PNG")
    data = buffer.data().data()
    calls = []

    def fetch(station):
        calls.append(station)
        if station == STATIONS[1]:
            raise OSError("offline")
        return data

    monkeypatch.setattr(gui, "fetch_logo", fetch)
    fetcher = gui.LogoFetcher()
    logos = fetcher._fetch()
    assert set(logos) == set(STATIONS) - {STATIONS[1]}
    # only the missing one is asked for again
    calls.clear()
    fetcher._fetch()
    assert calls == [STATIONS[1]]

    view = window.music_view
    view._on_logos(logos)
    _station, rect = view._station_rects()[0]
    shot = view.grab().toImage()
    for x in (rect.left() + 12, rect.center().x(), rect.right() - 12):
        assert shot.pixelColor(int(x), int(rect.center().y())).name() == "#ff0000"


def test_without_a_server_there_is_no_plex_tab(window):
    assert [name for name, _label in window.week_view.tabs] == ["climate", "week", "radar", "radio"]


def test_every_page_shows_the_time(window):
    for show in (window.show_climate, window.show_week, window.show_radar, window.show_music):
        show()
        page = window._stack.currentWidget()
        page.grab()
        assert page._time_text.count(":") == 1
        assert page._time_timer.isActive()
        window.show_clock()
        assert not page._time_timer.isActive()


def test_cross_returns_to_the_clock_from_every_page(window):
    for show in (window.show_climate, window.show_week, window.show_radar, window.show_music):
        show()
        page = window._stack.currentWidget()
        page.grab()
        _tap(window, page, QPointF(page.width() - 35, 30))
        assert window.is_clock_shown()
