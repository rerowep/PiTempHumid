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
from pi_temp_humid.calls import Call, History, format_number, merge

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


CALL_LIST = """<root>
<Call><Id>9</Id><Type>2</Type><Caller>0271234567</Caller><Name>Keller</Name><Port>-1</Port>
<Date>01.01.27 11:07</Date><Duration>0:00</Duration><Path/></Call>
<Call><Id>8</Id><Type>1</Type><Caller></Caller><Name/><Port>40</Port>
<Date>01.01.27 10:00</Date><Duration>0:42</Duration><Path>/download.lua?path=x</Path></Call>
<Call><Id>7</Id><Type>1</Type><Caller>0271234567</Caller><Name/><Port>40</Port>
<Date>01.01.27 09:00</Date><Duration>0:03</Duration><Path/></Call>
<Call><Id>6</Id><Type>1</Type><Caller>0271234567</Caller><Name/><Port>10</Port>
<Date>01.01.27 08:00</Date><Duration>0:14</Duration><Path/></Call>
<Call><Id>5</Id><Type>3</Type><Called>0271234567</Called><Name/><Port>10</Port>
<Date>01.01.27 07:00</Date><Duration>0:14</Duration><Path/></Call>
</root>"""


def test_unanswered_calls_of_the_fritzbox(service):
    found = service.unanswered(CALL_LIST)
    assert [(call["id"], call["number"], call["message"]) for call in found] == [
        (9, "0271234567", ""),
        (8, "anonymous", "0:42"),
        (7, "0271234567", ""),
    ]
    assert datetime.fromtimestamp(found[0]["time"]) == NOW


def test_the_fritzbox_is_asked_rarely_and_not_again_after_a_refusal(service, tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    clock, asked = [1000.0], []
    monkeypatch.setattr(service.time, "monotonic", lambda: clock[0])
    history = service.History()
    monkeypatch.setattr(history, "_fetch", lambda: asked.append(1) or [{"id": 9}])
    history.get()
    history.set_seen(9)
    history.set_seen(4)
    assert history.get() == {"seen": 9, "calls": [{"id": 9}]}
    assert len(asked) == 1

    def refuse():
        asked.append(1)
        raise service.urllib.error.HTTPError("http://fritz", 401, "no", None, None)

    monkeypatch.setattr(history, "_fetch", refuse)
    for seconds in (60, 120):
        clock[0] += seconds
        with pytest.raises(OSError, match="no answer"):
            history.get()
    assert len(asked) == 2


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
    assert format_number("0271234567") == "027 123 45 67"
    assert format_number("0041271234567") == "027 123 45 67"
    assert format_number("+4936814583") == "+4936814583"
    assert format_number("anonymous") == "Numéro masqué"


def test_missed_calls_are_marked_or_added():
    missed = Call(NOW, CALL.number, "", False, missed=True)
    other = Call(NOW - timedelta(hours=1), "044 123 45 67", "", False, missed=True, message="0:42")
    reported = Call(NOW + timedelta(seconds=40), CALL.number, "Keller", False)
    earlier = Call(NOW - timedelta(minutes=5), CALL.number, "Keller", False)
    merged = merge([reported, earlier], [missed, other])
    assert [(call.name, call.missed, call.message) for call in merged] == [
        ("Keller", True, ""),
        ("Keller", False, ""),
        ("", True, "0:42"),
    ]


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


def test_missed_calls_show_on_the_clock_until_the_list_is_opened(window, monkeypatch):
    sent = []
    monkeypatch.setattr(gui, "send_seen", lambda _url, newest: sent.append(newest))
    link, button = window._call_link, window.clock_widget.missed_button
    window.show_clock()
    assert not button.isVisible()
    missed = Call(NOW, "027 123 45 67", "", False, missed=True)
    message = Call(NOW, "044 123 45 67", "", False, missed=True, message="0:42")
    answer = History({7: missed, 8: missed, 9: message}, 7)
    link._on_history(answer)
    assert button.isVisible() and button.labels == ["1 manqué", "1 message"]
    assert not button.geometry().intersects(window.clock_widget.weather_strip.geometry())
    button.grab()
    _tap(window, button, QPointF(20, 20))
    assert window.is_calls_shown()
    window.calls_view.grab()
    for _ in range(100):
        if sent:
            break
        time.sleep(0.01)
    assert sent == [9]
    window.show_clock()
    link._on_history(answer)  # asked before the list was opened
    assert not button.isVisible()
