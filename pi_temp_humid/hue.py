"""One lamp or room of a Philips Hue Bridge, controlled in the home network without a cloud.

Pair once with ``python3 -m pi_temp_humid.hue <address of the bridge>``.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

TIMEOUT_S = 8
# The bridge is silent while nothing changes; reconnect then, as the connection may be dead.
STREAM_TIMEOUT_S = 120
PAIR_WAIT_S = 120
BUTTON_NOT_PRESSED = 101
DEFAULT_LAMP = "Office"
DAYS = {
    "monday": "lun",
    "tuesday": "mar",
    "wednesday": "mer",
    "thursday": "jeu",
    "friday": "ven",
    "saturday": "sam",
    "sunday": "dim",
}


@dataclass(frozen=True)
class Scene:
    """A scene of the room."""

    id: str
    name: str
    active: bool = False
    dynamic: bool = False  # has colours to move through
    moving: bool = False


@dataclass(frozen=True)
class Automation:
    """An automation made in the Hue app."""

    id: str
    name: str
    enabled: bool
    detail: str = ""  # when and where


@dataclass(frozen=True)
class Lamp:
    """Everything the screen shows about the lamp."""

    name: str
    on: bool
    brightness: float | None = None  # percent
    xy: tuple[float, float] | None = None
    mirek: int | None = None  # colour temperature, None while a colour is shown
    mirek_range: tuple[int, int] | None = None  # None: the lamp has no white tones
    has_color: bool = False
    reachable: bool = True
    speed: float | None = None  # 0 to 1, only while a scene moves
    scenes: tuple[Scene, ...] = ()
    automations: tuple[Automation, ...] = ()


def default_settings() -> Path:
    """Return the file that keeps the address, key and certificate of the bridge."""
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "pi_temp_humid" / "hue.json"


def _context(certificate: str) -> ssl.SSLContext:
    """Trust only this certificate; a bridge signs its own, for its id instead of its address."""
    context = ssl.create_default_context(cadata=certificate)
    context.check_hostname = False
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def _merge(target: dict, change: dict) -> None:
    for key, value in change.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value


class Hue:
    """Keep a copy of the bridge's resources up to date; the calls block, so use a thread."""

    def __init__(self, lamp: str = DEFAULT_LAMP, settings: Path | None = None) -> None:
        self.lamp = lamp
        try:
            saved = json.loads((settings or default_settings()).read_text())
            self._host, self._key = saved["host"], saved["key"]
            self._context = _context(saved["certificate"])
        except (OSError, ValueError, KeyError):
            self._host = self._key = ""
        self._resources: dict[str, dict] = {}
        self._lock = threading.Lock()

    @property
    def paired(self) -> bool:
        return bool(self._key)

    def _open(self, path: str, body: dict | None = None, timeout: float = TIMEOUT_S, accept: str = "application/json"):
        request = Request(
            f"https://{self._host}{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={"hue-application-key": self._key, "Accept": accept},
            method="GET" if body is None else "PUT",
        )
        return urlopen(request, timeout=timeout, context=self._context)

    # -- Reading --------------------------------------------------------------
    def load(self) -> None:
        """Read all resources of the bridge."""
        with self._open("/clip/v2/resource") as answer:
            resources = {item["id"]: item for item in json.load(answer)["data"]}
        with self._lock:
            self._resources = resources

    def listen(self) -> Iterator[None]:
        """Load everything, then follow the changes; yields after each one.

        Ends when the bridge was silent for a while: call it again.
        """
        # the stream first, so that no change gets lost in between
        # without "text/event-stream" the bridge does not answer before something changes
        with self._open("/eventstream/clip/v2", timeout=STREAM_TIMEOUT_S, accept="text/event-stream") as stream:
            self.load()
            yield
            try:
                for line in stream:
                    if line.startswith(b"data:"):
                        self._apply_events(json.loads(line[5:]))
                        yield
            except TimeoutError:
                return

    def _apply_events(self, events: list[dict]) -> None:
        if any(event["type"] in ("add", "delete") for event in events):
            self.load()
            return
        with self._lock:
            for event in events:
                for change in event.get("data", ()) if event["type"] == "update" else ():
                    if (resource := self._resources.get(change["id"])) is not None:
                        _merge(resource, change)

    def _of_type(self, *kinds: str) -> list[dict]:
        return [item for item in self._resources.values() if item["type"] in kinds]

    def _find(self) -> tuple[dict, list[dict], dict | None]:
        """Return what to switch, its lights and its room; a lamp goes before a room of that name."""
        wanted = self.lamp.strip().casefold()
        rooms = self._of_type("room", "zone")
        for light in self._of_type("light"):
            if light["metadata"]["name"].strip().casefold() == wanted:
                members = (light["id"], light["owner"]["rid"])
                room = next((r for r in rooms if any(c["rid"] in members for c in r["children"])), None)
                return light, [light], room
        for room in rooms:
            group = next((s["rid"] for s in room["services"] if s["rtype"] == "grouped_light"), None)
            if room["metadata"]["name"].strip().casefold() == wanted and group in self._resources:
                members = {child["rid"] for child in room["children"]}
                lights = [li for li in self._of_type("light") if {li["id"], li["owner"]["rid"]} & members]
                # a lamp follows quick changes better than a group
                return (lights[0] if len(lights) == 1 else self._resources[group]), lights, room
        raise LookupError(f"Lampe « {self.lamp} » introuvable")

    def state(self) -> Lamp:
        """Return the lamp as last reported.

        :raises LookupError: When the bridge has no lamp or room of that name.
        """
        with self._lock:
            target, lights, room = self._find()
            white = next((li["color_temperature"] for li in lights if li.get("color_temperature")), None)
            color = next((li["color"] for li in lights if li.get("color")), None)
            schema = (white or {}).get("mirek_schema") or {"mirek_minimum": 153, "mirek_maximum": 500}
            moves = [light.get("dynamics") or {} for light in lights]
            # a group that is off reports 0 %
            level = target if target["on"]["on"] else lights[0] if lights else target
            owners = {light["owner"]["rid"] for light in lights}
            links = [z["status"] for z in self._of_type("zigbee_connectivity") if z["owner"]["rid"] in owners]
            return Lamp(
                name=self.lamp,
                on=target["on"]["on"],
                brightness=(level.get("dimming") or {}).get("brightness"),
                xy=(color["xy"]["x"], color["xy"]["y"]) if color else None,
                mirek=(white or {}).get("mirek"),
                mirek_range=(schema["mirek_minimum"], schema["mirek_maximum"]) if white else None,
                has_color=color is not None,
                reachable=not links or "connected" in links,
                speed=next((d["speed"] for d in moves if d.get("status") == "dynamic_palette"), None),
                scenes=self._scenes(room),
                automations=self._automations(),
            )

    def _scenes(self, room: dict | None) -> tuple[Scene, ...]:
        scenes = [
            Scene(
                item["id"],
                item["metadata"]["name"],
                active=item.get("status", {}).get("active", "inactive") != "inactive",
                dynamic=len((item.get("palette") or {}).get("color", ())) > 1,
                moving=item.get("status", {}).get("active") == "dynamic_palette",
            )
            for item in self._of_type("scene")
            if room is not None and item["group"]["rid"] == room["id"]
        ]
        return tuple(sorted(scenes, key=lambda scene: scene.name.casefold()))

    def _automations(self) -> tuple[Automation, ...]:
        # the settings of switches and sensors are "behaviours" as well, in another category
        scripts = {
            item["id"]: item["metadata"].get("name", "")
            for item in self._of_type("behavior_script")
            if item["metadata"].get("category") == "automation"
        }
        found = [
            Automation(
                item["id"],
                item["metadata"].get("name") or scripts[item["script_id"]],
                item["enabled"],
                self._describe(item.get("configuration") or {}),
            )
            for item in self._of_type("behavior_instance")
            if item["script_id"] in scripts
        ]
        return tuple(sorted(found, key=lambda automation: automation.name.casefold()))

    def _describe(self, configuration: dict) -> str:
        """Return time, days and rooms of an automation, as far as it has them."""
        when = configuration.get("when") or {}
        moment = (when.get("time_point") or {}).get("time")
        days = when.get("recurrence_days") or ()
        rooms = [
            self._resources[place["group"]["rid"]]["metadata"]["name"]
            for place in configuration.get("where") or ()
            if "metadata" in self._resources.get((place.get("group") or {}).get("rid"), {})
        ]
        parts = (
            f"{moment['hour']:02}:{moment['minute']:02}" if moment else "",
            "tous les jours" if len(days) == len(DAYS) else " ".join(DAYS[day] for day in DAYS if day in days),
            ", ".join(rooms),
        )
        return " · ".join(filter(None, parts))

    # -- Changing -------------------------------------------------------------
    def change_lamp(self, change: dict) -> tuple[str, dict]:
        """Note a change of the lamp at once, before the bridge confirms it.

        :param change: Body as the bridge expects it, e.g. ``{"on": {"on": True}}``.
        :type change: dict
        :returns: Path and body for :meth:`send`.
        :rtype: tuple[str, dict]
        """
        with self._lock:
            target, lights, _room = self._find()
            for item in (target, *lights):
                _merge(item, change)
                if "color" in change and item.get("color_temperature"):
                    item["color_temperature"]["mirek"] = None
            return f"{target['type']}/{target['id']}", change

    def change_speed(self, speed: float) -> list[tuple[str, dict]]:
        """Note how fast the running scene moves; see :meth:`change_lamp`. A group has no speed of its own."""
        with self._lock:
            _target, lights, _room = self._find()
            change = {"dynamics": {"speed": speed}}
            for light in lights:
                _merge(light, change)
            return [(f"light/{light['id']}", change) for light in lights]

    @staticmethod
    def save_speed(scene: Scene, speed: float) -> tuple[str, dict]:
        """Return path and body that keep the speed for the next start of a scene."""
        return f"scene/{scene.id}", {"speed": speed}

    def change_automation(self, automation: Automation, enabled: bool) -> tuple[str, dict]:
        """Note that an automation is switched; see :meth:`change_lamp`."""
        with self._lock:
            self._resources[automation.id]["enabled"] = enabled
        return f"behavior_instance/{automation.id}", {"enabled": enabled}

    @staticmethod
    def recall(scene: Scene, moving: bool = False) -> tuple[str, dict]:
        """Return path and body that start a scene, still or moving through its colours."""
        return f"scene/{scene.id}", {"recall": {"action": "dynamic_palette" if moving else "active"}}

    def send(self, path: str, body: dict) -> None:
        """Send a change to the bridge."""
        with self._open(f"/clip/v2/resource/{path}", body) as answer:
            answer.read()


def pair(host: str, settings: Path | None = None, wait_s: float = PAIR_WAIT_S) -> bool:
    """Wait for the button on the bridge and save the key it hands out.

    :param host: Address of the bridge.
    :type host: str
    :param settings: File for the key, by default :func:`default_settings`.
    :type settings: Path | None
    :param wait_s: Seconds to wait for the button.
    :type wait_s: float
    :returns: False when the button was not pressed in time.
    :rtype: bool
    :raises RuntimeError: When the bridge refuses for another reason.
    """
    settings = settings or default_settings()
    certificate = ssl.get_server_certificate((host, 443), timeout=TIMEOUT_S)
    context = _context(certificate)
    body = json.dumps({"devicetype": "pi_temp_humid#raspberrypi"}).encode()
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        with urlopen(Request(f"https://{host}/api", data=body), timeout=TIMEOUT_S, context=context) as response:
            answer = json.load(response)[0]
        if "success" in answer:
            saved = {"host": host, "key": answer["success"]["username"], "certificate": certificate}
            settings.parent.mkdir(parents=True, exist_ok=True)
            # readable by the owner only from the start, as it holds the key
            settings.unlink(missing_ok=True)
            with os.fdopen(os.open(settings, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                json.dump(saved, file)
            return True
        if answer["error"]["type"] != BUTTON_NOT_PRESSED:
            raise RuntimeError(answer["error"]["description"])
        time.sleep(2)
    return False


def main() -> None:
    """Pair with the bridge whose address is given on the command line."""
    if len(sys.argv) != 2:
        sys.exit("Usage: python3 -m pi_temp_humid.hue <address of the bridge>")
    print("Press the round button on the Hue Bridge …", flush=True)
    sys.exit(None if pair(sys.argv[1]) else "The button was not pressed in time")


if __name__ == "__main__":
    main()
