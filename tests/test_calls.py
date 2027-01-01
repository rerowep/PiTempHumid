"""Tests for the phone calls: the service beside callblocker and the kiosk's banner and list."""

import io
import json
import time
from datetime import datetime, timedelta
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest
from PySide6.QtCore import QPointF

from pi_temp_humid import calls, gui
from pi_temp_humid.calls import Call, format_number

SERVICE = Path(__file__).parents[1] / "packaging" / "calls" / "call-events"
NOW = datetime(2027, 1, 1, 11, 7)
CALL = Call(NOW, "027 123 45 67", "Keller", False)


@pytest.fixture(scope="module")
def service():
    loader = SourceFileLoader("call_events", str(SERVICE))
    module = module_from_spec(spec_from_loader("call_events", loader))
    loader.exec_module(module)
    return module


class FakeLink(gui.CallLink):
    def __init__(self):
        super().__init__("")

    def start(self):
        """Tests deliver the calls themselves."""


@pytest.fixture
def window(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    monkeypatch.setenv("PI_TEMP_SIMULATE", "1")
    win = gui.MainWindow(db_path=db_path, call_link=FakeLink())
    win.resize(784, 468)
    win.show()
    qapp.processEvents()
    yield win
    win.shutdown()
    win.close()
    win.deleteLater()


def _tap(window, widget, pos):
    window._last_press = None
    window.on_user_activity(QPointF(widget.mapToGlobal(pos.toPoint())))
    window.on_user_release()


# -- Service ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Incoming call: number='+4127' name='Keller' allowlist='main'", ("+4127", "Keller", False)),
        ("Incoming call: number='+4127' name='L\\'Atelier' blocked blocklist='x'", ("+4127", "L'Atelier", True)),
        ("Incoming call: number='anonymous' blocked", ("anonymous", "", True)),
        ("Incoming call: number='+4127'", ("+4127", "", False)),
    ],
)
def test_log_lines_of_callblocker(service, message, expected):
    call = service.parse({"MESSAGE": message, "__REALTIME_TIMESTAMP": str(int((time.time() - 5) * 1e6))})
    assert (call["number"], call["name"], call["blocked"]) == expected
    assert 4 < call["age"] < 7


def test_other_log_lines_are_ignored(service):
    assert service.parse({"MESSAGE": "Modem ready", "__REALTIME_TIMESTAMP": "1"}) is None
    # journalctl gives binary messages as a list of bytes
    assert service.parse({"MESSAGE": [1, 2], "__REALTIME_TIMESTAMP": "1"}) is None


# -- Listening ----------------------------------------------------------------
def test_only_a_fresh_call_is_ringing(monkeypatch):
    events = [
        {"time": NOW.timestamp(), "age": age, "number": "+41271234567", "name": "", "blocked": False}
        for age in (3600, 0.2)
    ]
    answer = b": still here\n\n" + b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    monkeypatch.setattr(calls, "urlopen", lambda *_args, **_kwargs: io.BytesIO(answer))
    received = list(calls.listen("http://phone/calls"))
    assert [is_ringing for _call, is_ringing in received] == [False, True]
    assert received[0][0] == Call(NOW, "027 123 45 67", "", False)


def test_numbers():
    assert format_number("+41791234567") == "079 123 45 67"
    assert format_number("+4936814583") == "+4936814583"
    assert format_number("anonymous") == "Numéro masqué"


# -- Screen -------------------------------------------------------------------
def test_nothing_of_the_calls_without_the_service(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    monkeypatch.setenv("PI_TEMP_SIMULATE", "1")
    win = gui.MainWindow(db_path=db_path)
    try:
        assert "calls" not in dict(win.week_view.tabs)
    finally:
        win.shutdown()
        win.deleteLater()


def test_call_lights_up_quietens_the_music_and_a_tap_closes_it(window, monkeypatch):
    sent = []
    monkeypatch.setattr(window._player, "_send", lambda *command: sent.append(command[-1]))
    window._dim_enabled, window._manual_dim, window._awake = True, True, False
    window.show_clock()
    assert window.is_dimmed()
    window._call_link._on_call(CALL, True)
    assert window.call_banner.isVisible() and not window.is_dimmed()
    window.call_banner.grab()
    _tap(window, window.call_banner, QPointF(300, 200))
    assert not window.call_banner.isVisible() and window.is_clock_shown()
    assert window.is_dimmed()
    volume = window._player.volume
    assert sent == [round(volume * 0.25), volume]


def test_banner_goes_by_itself(window):
    window._call_link._on_call(CALL, True)
    window.call_banner._timer.timeout.emit()
    assert not window.call_banner.isVisible()


def test_old_repeated_and_blocked_calls_show_no_banner(window):
    link = window._call_link
    link._on_call(CALL, False)
    link._on_call(CALL, True)
    link._on_call(Call(NOW + timedelta(minutes=1), "+4936814583", "", True), True)
    assert not window.call_banner.isVisible()
    assert [call.blocked for call in link.calls] == [True, False]


def test_list_shows_the_newest_calls(window):
    for minute in range(12):
        window._call_link._on_call(Call(NOW + timedelta(minutes=minute), str(minute), "", False), False)
    assert [call.number for call in window._call_link.calls][:2] == ["11", "10"]
    assert len(window._call_link.calls) == gui.CALLS_LISTED
    window.show_week()
    _tap(window, window.week_view, window.week_view._tab_rects()["calls"].center())
    assert window.is_calls_shown()
    window.calls_view.grab()
    _tap(window, window.calls_view, QPointF(300, 300))
    assert window.is_clock_shown()


def test_all_tabs_leave_room_for_the_weather(window):
    page = window.calls_view
    page.resize(784, 468)
    page.tabs = page.TABS
    close = page.width() - page.MARGIN - page.CLOSE_WIDTH
    assert close - page._tab_rects()["calls"].right() > 100
