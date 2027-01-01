import copy
import io
import json
import stat

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor

from pi_temp_humid import gui, hue

WHITE = {"mirek": 359, "mirek_valid": True, "mirek_schema": {"mirek_minimum": 153, "mirek_maximum": 500}}


def _light(name, owner):
    return {
        "id": f"light-{name}",
        "type": "light",
        "owner": {"rid": owner},
        "metadata": {"name": name},
        "on": {"on": False},
        "dimming": {"brightness": 80.0},
        "color": {"xy": {"x": 0.45, "y": 0.41}},
        "color_temperature": copy.deepcopy(WHITE),
    }


def _room(name, devices):
    return [
        {
            "id": f"room-{name}",
            "type": "room",
            "metadata": {"name": name},
            "children": [{"rid": device} for device in devices],
            "services": [{"rid": f"group-{name}", "rtype": "grouped_light"}],
        },
        {"id": f"group-{name}", "type": "grouped_light", "on": {"on": False}, "dimming": {"brightness": 0.0}},
    ]


def _resources(scenes=1):
    where = [{"group": {"rid": "room-Office", "rtype": "room"}}]
    days = ["monday", "tuesday"]
    wake_up = {
        "where": where,
        "when": {"recurrence_days": days, "time_point": {"time": {"hour": 7, "minute": 0}, "type": "time"}},
    }
    return [
        _light("Computer", "d1"),
        _light("Tisch", "d2"),
        _light("Schrank", "d3"),
        *_room("Office", ["d1"]),
        *_room("Living room", ["d2", "d3"]),
        {"id": "z1", "type": "zigbee_connectivity", "owner": {"rid": "d1"}, "status": "connected"},
        *(
            {
                "id": f"scene-{index}",
                "type": "scene",
                "metadata": {"name": f"Scene {index:02}"},
                "group": {"rid": "room-Office"},
                "status": {"active": "inactive"},
            }
            for index in range(scenes)
        ),
        {"id": "other", "type": "scene", "metadata": {"name": "Other"}, "group": {"rid": "room-Living room"}},
        {"id": "s1", "type": "behavior_script", "metadata": {"name": "Wake", "category": "automation"}},
        {"id": "s2", "type": "behavior_script", "metadata": {"name": "Dimmer", "category": "accessory"}},
        {
            "id": "a1",
            "type": "behavior_instance",
            "script_id": "s1",
            "metadata": {"name": "Wake up"},
            "enabled": True,
            "configuration": wake_up,
        },
        {"id": "a2", "type": "behavior_instance", "script_id": "s2", "metadata": {"name": "Switch"}, "enabled": True},
    ]


class FakeHue(hue.Hue):
    """A bridge in memory."""

    def __init__(self, lamp="office", resources=None):
        super().__init__(lamp)
        self.answers = {"/clip/v2/resource": {"data": resources or _resources()}}
        self.load()

    def _open(self, path, body=None, timeout=0, accept="application/json"):
        assert accept == ("text/event-stream" if path.startswith("/event") else "application/json")
        return io.BytesIO(self.answers[path] if path.startswith("/event") else json.dumps(self.answers[path]).encode())


class FakeLink(gui.LampLink):
    """Collect what would be sent."""

    def start(self):
        self._refresh()

    def sent(self):
        sent = dict(self._waiting)
        self._waiting.clear()
        return sent


@pytest.fixture
def make_window(qapp, db_path, monkeypatch):
    windows = []
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    monkeypatch.setenv("PI_TEMP_SIMULATE", "1")

    def make(**kwargs):
        win = gui.MainWindow(db_path=db_path, lamp_links=[FakeLink(FakeHue(**kwargs))])
        win.resize(800, 480)
        win.show()
        qapp.processEvents()
        windows.append(win)
        return win

    yield make
    for win in windows:
        win.shutdown()
        win.close()
        win.deleteLater()


@pytest.fixture
def window(make_window):
    return make_window()


def _press(window, widget, pos):
    window._last_press = None
    window.on_user_activity(QPointF(widget.mapToGlobal(pos.toPoint())))


def _tap(window, widget, pos):
    _press(window, widget, pos)
    window.on_user_release()


# -- Bridge -------------------------------------------------------------------
def test_room_with_one_lamp_is_that_lamp():
    bridge = FakeHue()
    lamp = bridge.state()
    assert (lamp.name, lamp.on, lamp.brightness, lamp.mirek) == ("office", False, 80.0, 359)
    assert lamp.has_color and lamp.reachable
    assert [scene.name for scene in lamp.scenes] == ["Scene 00"]
    assert bridge.change_lamp({"on": {"on": True}})[0] == "light/light-Computer"


def test_room_with_more_lamps_is_switched_as_a_group():
    bridge = FakeHue("Living Room")
    # a group that is off reports 0 %
    assert bridge.state().brightness == 80.0
    path, _body = bridge.change_lamp({"on": {"on": True}, "dimming": {"brightness": 30}})
    assert path == "grouped_light/group-Living room"
    assert (bridge.state().on, bridge.state().brightness) == (True, 30)


def test_lamp_goes_before_room_and_unknown_name_is_reported():
    assert FakeHue("tisch").change_lamp({})[0] == "light/light-Tisch"
    with pytest.raises(LookupError, match="Garage"):
        FakeHue("Garage").state()


def test_only_automations_are_listed_with_time_and_room():
    (automation,) = FakeHue().state().automations
    assert (automation.name, automation.enabled) == ("Wake up", True)
    assert automation.detail == "07:00 · lun mar · Office"


def test_automation_with_unknown_settings_is_still_listed():
    resources = _resources()
    for item in resources:
        if item["id"] == "a1":
            item["configuration"] = {"where": [{"group": {"rid": "gone"}}], "when": {"time_point": {"type": "sunset"}}}
    assert FakeHue(resources=resources).state().automations[0].detail == ""


def test_changes_from_outside_are_followed():
    bridge = FakeHue()
    update = {"id": "light-Computer", "on": {"on": True}, "color_temperature": {"mirek": None, "mirek_valid": False}}
    events = [{"type": "update", "data": [update, {"id": "unknown", "on": {"on": True}}]}]
    bridge.answers["/eventstream/clip/v2"] = b": hi\n\nid: 1:0\ndata: " + json.dumps(events).encode() + b"\n\n"
    states = [bridge.state() for _change in bridge.listen()]
    assert [(lamp.on, lamp.mirek) for lamp in states] == [(False, 359), (True, None)]
    assert states[1].mirek_range == (153, 500)


def test_new_scene_reloads_everything():
    bridge = FakeHue()
    bridge.answers["/clip/v2/resource"] = {"data": _resources(scenes=3)}
    bridge._apply_events([{"type": "add", "data": [{"id": "scene-1", "type": "scene"}]}])
    assert len(bridge.state().scenes) == 3


def test_lamp_without_power_is_not_reachable():
    bridge = FakeHue()
    bridge._apply_events([{"type": "update", "data": [{"id": "z1", "status": "connectivity_issue"}]}])
    assert not bridge.state().reachable


def test_pairing_waits_for_the_button_and_protects_the_key(monkeypatch, tmp_path):
    answers = [
        [{"error": {"type": 101, "description": "link button not pressed"}}],
        [{"success": {"username": "secret"}}],
    ]
    monkeypatch.setattr(hue.ssl, "get_server_certificate", lambda *_args, **_kwargs: "PEM")
    monkeypatch.setattr(hue, "_context", lambda _certificate: None)
    monkeypatch.setattr(hue.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(hue, "urlopen", lambda *_args, **_kwargs: io.BytesIO(json.dumps(answers.pop(0)).encode()))
    settings = tmp_path / "new" / "hue.json"
    assert hue.pair("bridge", settings)
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert hue.Hue(settings=settings).paired
    assert not hue.Hue(settings=tmp_path / "missing.json").paired


# -- Screen -------------------------------------------------------------------
def test_nothing_of_the_lamp_without_a_bridge(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    monkeypatch.setenv("PI_TEMP_SIMULATE", "1")
    win = gui.MainWindow(db_path=db_path)
    try:
        assert not win.clock_widget.lamp_buttons
        assert "lamp" not in dict(win.week_view.tabs)
    finally:
        win.shutdown()
        win.deleteLater()


def test_tap_on_the_clock_switches_and_holding_opens_the_page(window):
    button = window.clock_widget.lamp_buttons[0]
    _press(window, button, QPointF(20, 20))
    assert not window._lamp_links[0].sent()  # only on release
    window.on_user_release()
    assert window._lamp_links[0].sent() == {"light/light-Computer": {"on": {"on": True}}}
    assert window.is_clock_shown() and button.lamp.on

    _press(window, button, QPointF(20, 20))
    window._long_press_timer.stop()
    window._on_long_press()
    window.on_user_release()
    assert window.is_lamp_shown() and not window._lamp_links[0].sent()


def test_first_tap_in_the_dark_does_not_switch(window):
    window._dim_enabled = window._manual_dim = True
    window._awake = False
    window._backlight = type("Light", (), {"set_percent": lambda *_args: None})()
    _tap(window, window.clock_widget.lamp_buttons[0], QPointF(20, 20))
    assert not window._lamp_links[0].sent() and window.is_clock_shown()


def test_buttons_end_the_weather_row(window):
    face = window.clock_widget
    face.weather_strip.show()
    face._place_children()
    strip, lamp, music = (w.geometry() for w in (face.weather_strip, face.lamp_buttons[0], face.music_button))
    assert strip.right() < music.left() and music.right() < lamp.left()
    assert lamp.size() == music.size() and lamp.top() == music.top()


def test_brightness_slider(window):
    window.show_lamp()
    view, slider = window.lamp_view, window.lamp_view._slider_rects()["brightness"]
    _press(window, view, slider.center())
    assert window._lamp_links[0].sent() == {"light/light-Computer": {"on": {"on": True}, "dimming": {"brightness": 50}}}
    view._drag_to(QPointF(-50, 0))
    assert window._lamp_links[0].lamp.brightness == 1
    window.on_user_release()
    view._drag_to(slider.center())
    assert window._lamp_links[0].lamp.brightness == 1


def test_colour_and_white_replace_each_other(window):
    window.show_lamp()
    view, link = window.lamp_view, window._lamp_links[0]
    field = view._field_rect()
    _tap(window, view, field.topLeft() + QPointF(1, 1))
    assert link.lamp.mirek is None
    assert gui._lamp_color(link.lamp).hsvHueF() == pytest.approx(0, abs=0.02)
    _tap(window, view, view._part_rects()["white"].center())
    _tap(window, view, field.center())
    (body,) = link.sent().values()
    assert "color" not in body and body["color_temperature"]["mirek"] == pytest.approx(326, abs=2)


@pytest.mark.parametrize("name", ["#ff0000", "#00ff00", "#0000ff", "#ff8000", "#80c0ff"])
def test_colours_survive_the_conversion(name):
    back = gui._xy_to_color(*gui._color_to_xy(QColor(name)))
    for a, b in zip(back.getRgb(), QColor(name).getRgb(), strict=True):
        assert a == pytest.approx(b, abs=4)


def test_automation_is_switched(window):
    window.show_lamp()
    view = window.lamp_view
    _tap(window, view, view._part_rects()["automations"].center())
    ((_automation, rect),) = view._item_rects()
    view.grab()
    _tap(window, view, rect.center())
    assert window._lamp_links[0].sent() == {"behavior_instance/a1": {"enabled": False}}
    assert not window._lamp_links[0].lamp.automations[0].enabled


def test_scenes_page_through_and_start(make_window):
    window = make_window(resources=_resources(scenes=10))
    window.show_lamp()
    view = window.lamp_view
    _tap(window, view, view._part_rects()["scenes"].center())
    assert len(view._item_rects()) == 8
    up, down = view._page_rects().values()
    _tap(window, view, up.center())
    assert view.first == 0
    _tap(window, view, down.center())
    view.grab()
    assert [scene.name for scene, _rect in view._item_rects()] == ["Scene 08", "Scene 09"]
    _tap(window, view, view._item_rects()[1][1].center())
    assert window._lamp_links[0].sent() == {"scene/scene-9": {"recall": {"action": "active"}}}


def test_scene_with_colours_starts_still_or_moving(make_window):
    resources = _resources(scenes=2)
    scene = next(item for item in resources if item["id"] == "scene-0")
    scene["palette"] = {"color": [{}, {}]}
    window = make_window(resources=resources)
    window.show_lamp()
    view, link = window.lamp_view, window._lamp_links[0]
    view.part = "scenes"
    (_scene, rect), (plain, plain_rect) = view._item_rects()
    play = rect.center() + QPointF(rect.width() / 2 - 20, 0)

    _tap(window, view, rect.center())
    assert link.sent() == {"scene/scene-0": {"recall": {"action": "active"}}}
    _tap(window, view, play)
    assert link.sent() == {"scene/scene-0": {"recall": {"action": "dynamic_palette"}}}

    link.hue._apply_events([{"type": "update", "data": [{"id": "scene-0", "status": {"active": "dynamic_palette"}}]}])
    link._on_report("")
    view.grab()
    assert link.lamp.scenes[0].active and link.lamp.scenes[0].moving
    _tap(window, view, play)
    assert link.sent() == {"scene/scene-0": {"recall": {"action": "active"}}}

    assert not plain.dynamic
    _tap(window, view, plain_rect.center() + QPointF(plain_rect.width() / 2 - 20, 0))
    assert link.sent() == {"scene/scene-1": {"recall": {"action": "active"}}}


@pytest.mark.parametrize("name", ["office", "Living room"])
def test_speed_of_a_moving_scene(make_window, name):
    resources = _resources()
    for item in resources:
        if item["id"] in ("scene-0", "other"):
            item.update(palette={"color": [{}, {}]}, status={"active": "dynamic_palette"})
        elif item["type"] == "light":
            item["dynamics"] = {"status": "dynamic_palette", "speed": 0.6}
    window = make_window(lamp=name, resources=resources)
    window.show_lamp()
    view, link = window.lamp_view, window._lamp_links[0]
    lights, scene = (["Computer"], "scene-0") if name == "office" else (["Tisch", "Schrank"], "other")
    sliders = view._slider_rects()
    assert sliders["brightness"].right() < sliders["speed"].left()
    view.grab()

    _press(window, view, sliders["speed"].center())
    assert link.sent() == {f"light/light-{light}": {"dynamics": {"speed": 0.5}} for light in lights}
    assert link.lamp.speed == 0.5
    window.on_user_release()
    assert link.sent() == {f"scene/{scene}": {"speed": 0.5}}

    for light in lights:
        link.hue._apply_events([{"type": "update", "data": [{"id": f"light-{light}", "dynamics": {"status": "none"}}]}])
    link._hold_timer.stop()
    _press(window, view, sliders["speed"].center())
    link._on_report("")
    assert list(view._slider_rects()) == ["brightness"]
    view._drag_to(QPointF(0, 0))
    window.on_user_release()


def test_without_scenes_there_is_no_part_for_them(make_window):
    window = make_window(resources=_resources(scenes=0))
    assert list(window.lamp_view._part_rects()) == ["color", "white", "automations"]


def test_old_reports_do_not_move_the_controls_back(window):
    link = window._lamp_links[0]
    link.toggle()
    link.hue._apply_events([{"type": "update", "data": [{"id": "light-Computer", "on": {"on": False}}]}])
    link._on_report("")
    assert link.lamp.on
    link._hold_timer.stop()
    link._on_report("")
    assert not link.lamp.on


def test_bridge_away_and_back(window):
    link, view = window._lamp_links[0], window.lamp_view
    window.show_lamp()
    link._on_report("timed out")
    assert window.clock_widget.lamp_buttons[0].lamp is None
    assert view._message == "Pont Hue injoignable"
    view.grab()
    _tap(window, view, view._power_rect().center())
    assert not link.sent() and window.is_lamp_shown()
    link._on_report("")
    assert window.clock_widget.lamp_buttons[0].lamp is not None


def test_refused_change_shows_the_real_state(window, monkeypatch):
    link = window._lamp_links[0]
    link.toggle()
    ((path, body),) = link.sent().items()

    def refuse(*_args):
        raise OSError("refused")

    monkeypatch.setattr(link.hue, "send", refuse)
    link._hold_timer.stop()
    link._deliver(path, body)
    assert not link.lamp.on


def test_header_of_the_lamp_page_returns_to_the_clock(window):
    window.show_lamp()
    _tap(window, window.lamp_view, QPointF(window.lamp_view.width() - 35, 30))
    assert window.is_clock_shown()


def test_several_lamps_have_their_own_buttons(qapp, db_path, monkeypatch):
    monkeypatch.setenv("PI_TEMP_WEATHER", "0")
    monkeypatch.setenv("PI_TEMP_SIMULATE", "1")
    office, computer = links = [FakeLink(FakeHue(lamp=name)) for name in ("Office", "Computer")]
    win = gui.MainWindow(db_path=db_path, lamp_links=links)
    try:
        win.resize(800, 450)
        win.show()
        qapp.processEvents()
        first, second = win.clock_widget.lamp_buttons
        assert first.geometry().right() < second.geometry().left()
        assert (first.name, second.name) == ("Office", "Computer")
        _tap(win, second, QPointF(20, 20))
        assert computer.sent() and not office.sent()

        _press(win, second, QPointF(20, 20))
        win._long_press_timer.stop()
        win._on_long_press()
        win.on_user_release()
        view = win.lamp_view
        assert win.is_lamp_shown() and view.link is computer
        _tap(win, view, view._lamp_rects()[0][1].center())
        assert view.link is office and win.is_lamp_shown()
        _tap(win, view, view._power_rect().center())
        assert office.sent() and not computer.sent()
        assert view._lamp_rects()[-1][1].bottom() < view._power_rect().top()
    finally:
        win.shutdown()
        win.deleteLater()
