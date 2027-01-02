# pi_temp_humid

Read temperature and humidity from an AM2302/DHT22 or DHT11 sensor on a
Raspberry Pi, store readings in SQLite and show them on a fullscreen
touchscreen GUI (chart + idle clock).

## Quick start

```bash
uv sync --extra dev
uv run pi-temp-humid read --simulate          # one simulated reading
uv run pi-temp-humid read --pin 11 --save-db readings.db
uv run poe gui_sim                            # GUI with simulated sensor 
uv run poe gui                                # GUI with the real sensor
```

## Development

```bash
uv run poe tests
uv run poe lint
uv run poe format
```

## GUI controls

- The two tiles show the last reading, its trend over the last hour, the
  lowest and highest value of the time range on the charts and whether the
  humidity is comfortable (40–60 %).
- "Jour | Semaine | Mois" sets the time range of both charts. Drag a chart to
  pan, mouse wheel to zoom; double-tap or the range button returns to "now".
- "Effacer…" deletes all stored readings after a confirmation.
- The app starts on a large flip clock; tap it for the charts of room temperature and humidity.
- All pages share the bar at the top: time, "Climat | Semaine | Radar | Radio | Plex | Lumière",
  outdoor temperature and ✕. The ✕, or `PI_TEMP_CLOCK_IDLE` seconds without input, brings
  the clock back.
- Below the clock a weather strip shows the outdoor weather now and the next
  five days (Open-Meteo, MeteoSwiss ICON-CH2 filled up with `best_match`,
  no API key). Tap it for the seven-day forecast; tap again to return.
  Updates every 30 minutes; after 3 hours without an update it is dimmed.
- "Radar" shows the precipitation radar: the last two hours in five-minute steps (MeteoSwiss open data, rain
  rate in mm/h, no forecast; snow is not marked separately) on a swisstopo
  map. The first view reaches about 210 km west of Martigny, as most of the
  weather comes from the south-west. Drag the map to move it, zoom with + and
  −; the round button goes back to the first view, a tap to the clock. Images
  are only loaded while the radar is open; the map is kept in `~/.cache/pi_temp_humid`. Mountains hide some light rain or snow from the radar.
- When rain or snow is expected within two hours, a bar below the clock says
  when it starts or ends (Open-Meteo, 15-minute steps). Tap it for the radar.
- From 00:00 to 07:00 the backlight is dimmed to 5 %. A touch lights it up
  (the first tap in the dark changes nothing else) until the idle timeout.
  Hold a finger on the clock for about a second to dim at once; hold again
  to undo. A manual dim ends at 07:00. On exit full brightness is restored.
- **Quit:** `Esc` or `Ctrl+Q` on an attached keyboard, `Ctrl+C` in the
  terminal, or `sudo systemctl stop pi_temp_humid` / `pkill -f pi_temp_humid.gui`.

### Music

Tap the note beside the weather, or the "Radio" tab, to play internet radio on a
Bluetooth speaker. Music goes on when the screen returns to the clock; the note is
coloured while it plays. One minute after "stop" the speaker is disconnected, so
other devices can use it. The stations are listed in `pi_temp_humid/player.py`;
their logos are downloaded once and kept in `~/.cache/pi_temp_humid`.

The cover of the current Plex track, or for a radio the cover of the song, the picture of
the show (radioeins) or else the logo of the station, is shown beside the volume; a tap
enlarges it. Song covers are looked up by artist and title in Apple's iTunes search, for
FluxFM on its own server, and only while the music page or the clock is shown. The clock
shows the same picture in place of the note.

With `PI_TEMP_PLEX` set, the "Plex" tab shows the playlists and albums of a Plex server; a tap plays the whole album or playlist, smart playlists in random order (at most 500 titles). "Genres" lists the album collections of the
library: a tap shows the albums of one, "Tout mélanger" plays all of them in random order. The first time, the
screen shows a code to enter on plex.tv/link. The link is kept in
`~/.config/pi_temp_humid/plex.json`; delete that file, and remove "PiTempHumid" from the
devices of the Plex account, to undo it.

It needs `sudo apt install --no-install-recommends mpv bluez-alsa-utils libasound2-plugin-bluez`
and a speaker paired once with `bluetoothctl` (`scan on`, `pair`, `trust`). The app
limits the speaker channel before it plays anything and refuses to play if it cannot.

Korean, Chinese and Japanese names show as empty boxes without a matching font:
`sudo apt install --no-install-recommends fonts-noto-cjk`, then restart the app.

### Hue lamp

Once paired with a Philips Hue Bridge, a lamp button stands beside the note on the clock,
in the colour the lamp shines in. A tap switches the lamp, holding it opens the "Lumière"
page with brightness, colour, white tones, the scenes of the room and the automations of the
bridge. Automations are switched on and off here, but made and changed in the Hue app; they run
in the bridge, also while the Pi is off. Everything stays in the home network, and changes
from the Hue app or a wall switch show up by themselves. Scenes with several colours have a
▶ that starts them moving; the rest of the button starts them still. While a scene moves, a
second slider sets its speed, which is saved in the scene on the bridge.

```bash
python3 -m pi_temp_humid.hue 192.168.1.20   # address of the bridge; then press its button
sudo systemctl restart pi_temp_humid
```

Run it as the user of the service. The key is kept in `~/.config/pi_temp_humid/hue.json`;
delete that file to remove the lamp from the screen. `PI_TEMP_HUE_LAMP` names the lamp, room
or zone; a lamp goes before a room of the same name.

### Phone calls

With a [callblocker](https://github.com/pamapa/callblocker) in the home network, the screen shows
who is calling, lights up and turns the music down. A tap closes it; otherwise it goes after
40 seconds, as the end of a call is not reported. Blocked calls are only listed on the "Appels"
page. On the computer that runs callblocker, with the addresses of the kiosk, the only ones that
may ask for the calls:

```bash
sudo ./scripts/install_call_events.sh 192.168.1.30 192.168.1.46
```

Then set `PI_TEMP_CALLS` on the kiosk.

callblocker does not know whether anybody answered. With a Fritzbox as router, the clock also shows
how many calls were missed and how many messages are new on its answering machine, until the
"Appels" page is opened on any of the screens. The Fritzbox is only read. Give it a user `kiosk`
with no right but the one for voice messages and the call list, store the password on the computer
that runs callblocker, and run the script above (again):

```bash
sudo sh -c 'umask 077; mkdir -p /etc/call-events; systemd-ask-password > /etc/call-events/fritz.pass'
```

## Configuration (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `PI_TEMP_DB` | `readings.db` | SQLite file |
| `PI_TEMP_SENSOR` | `AM2302` | `AM2302`, `DHT22` or `DHT11`; `none` = no readings, charts and tiles |
| `PI_TEMP_PIN` | `11` | BCM GPIO number of the sensor data line (GUI and CLI) |
| `PI_TEMP_DHT_DRIVER` | `auto` | `auto`, `adafruit` (CircuitPython) or `legacy` (`Adafruit_DHT`) |
| `PI_TEMP_TEMP_OFFSET` | `0` | Calibration: °C added to every sensor reading |
| `PI_TEMP_HUM_OFFSET` | `0` | Calibration: % RH added to every sensor reading (result kept within 0–100) |
| `PI_TEMP_SIMULATE` | `0` | `1` = random readings, no hardware |
| `PI_TEMP_INTERVAL` | `5` | Minutes between two readings |
| `PI_TEMP_CLOCK_IDLE` | `60` | Seconds of inactivity before the clock appears |
| `PI_TEMP_START_CLOCK` | `1` | `0` = start on the chart instead of the clock |
| `PI_TEMP_PRUNE_ENABLED` | `1` | Delete old readings at start and daily |
| `PI_TEMP_PRUNE_MONTHS` | `3` | Age limit for pruning |
| `PI_TEMP_WEATHER` | `1` | `0` = no weather strip, no network access |
| `PI_TEMP_WEATHER_LAT` / `PI_TEMP_WEATHER_LON` | Martigny | Forecast location (decimal degrees) |
| `PI_TEMP_WEATHER_NAME` | `Martigny` | Place name shown on the week view |
| `PI_TEMP_PLEX` | – | Address of a Plex server, e.g. `http://192.168.1.10:32400` |
| `PI_TEMP_HUE_LAMP` | `Office` | Hue lamp, room or zone to control, once a bridge is paired; several with commas between them |
| `PI_TEMP_CALLS` | – | Where to get the phone calls, e.g. `http://192.168.1.5:8089/calls` |
| `PI_TEMP_BACKUPS` | – | Folder with one file per computer that holds the date of its last backup (`date -Is`); the clock names those older than 8 days |
| `PI_TEMP_ONAIR` | `1` | `0` = no lookup of covers for the radio, only logos |
| `PI_TEMP_SPEAKER` | `EB:82:FC:04:AC:0B` | Bluetooth address of the speaker, or `pulse:` and how the name of a PipeWire output starts, e.g. `pulse:raop_sink.iHome` for an AirPlay speaker |
| `PI_TEMP_SPEAKER_LIMIT` | `90` / `40` | Loudest level of the speaker (Bluetooth 0–127, output 0–100 %); the volume slider works below it |
| `PI_TEMP_VOLUME` | `50` | Position of the volume slider after a start |
| `PI_TEMP_DIM` | `1` | `0` = never touch the backlight |
| `PI_TEMP_DIM_START` / `PI_TEMP_DIM_END` | `00:00` / `07:00` | Night window (may wrap past midnight) |
| `PI_TEMP_DIM_LEVEL` | `5` | Night brightness in percent |
| `PI_TEMP_LIGHT_SENSOR` | – | File of a light sensor that sets the brightness by day |
| `PI_TEMP_DESKTOP` | – | Command that the key F3 runs to change to the desktop |
| `PIQT_FORCE_EGLFS` | unset | Use Qt's `eglfs` platform (fullscreen, no desktop) |

## Running on the Pi as a service

The service uses the system Python, so the radar needs `h5py` from Debian:
`sudo apt install python3-h5py`.

```bash
sudo ./scripts/install_service.sh --workdir /opt/pi_temp_humid
sudo systemctl status pi_temp_humid
journalctl -u pi_temp_humid -f
```

The service restarts only after a crash; quitting with `Esc` leaves it stopped.

### On a Seeed reTerminal

`packaging/reterminal` has the settings for its screen, touch, keys and light
sensor. The app takes the place of the desktop:

```bash
sudo ./scripts/install_service.sh --workdir /opt/pi_temp_humid
sudo install -D -m 644 packaging/reterminal/kms.json /etc/pi_temp_humid/kms.json
sudo install -D -m 644 packaging/reterminal/reterminal.conf /etc/systemd/system/pi_temp_humid.service.d/reterminal.conf
sudo loginctl enable-linger pi            # keeps the sound server running
sudo systemctl set-default multi-user.target
```

Keys: F1 clock, F2 music, F3 desktop, green key screen off and on.

### Watchdogs for Wi-Fi and Bluetooth

Optional, for a Pi 3B with NetworkManager. Two systemd timers bring the
connections back without a restart:

- `wifi-watchdog` (every 2 minutes) reconnects `wlan0` when the router does not
  answer, and reloads the Wi-Fi driver if that is not enough.
- `bluetooth-watchdog` (every minute) reloads the Bluetooth driver when the
  chip hangs (`tx timeout` in the kernel log).

```bash
sudo ./scripts/install_watchdogs.sh                 # Wi-Fi always on
sudo ./scripts/install_watchdogs.sh --wifi-off 1 6  # switched off 01:00-06:00
```

Run it while the Wi-Fi is connected: the current connection is the one that is
watched. It is stored in `/etc/default/wifi-watchdog`, which a later install
leaves alone unless `--wifi-off` is given. Logs: `/var/log/wifi-watchdog.log`
and `/var/log/bluetooth-watchdog.log`.

### Official 7" touchscreen: touch stops responding

If Qt logs two touch devices (`raspberrypi-ts` and `generic ft5x06`), the
firmware and the kernel driver are both polling the same touch controller,
which makes touch fail intermittently. Keep only the kernel driver by adding
this to `config.txt` on the boot partition and rebooting:

```text
disable_touchscreen=1
```

### Locked out of a fullscreen Pi

Put the SD card in another computer and append (to the single line) in
`cmdline.txt` on the boot partition:

```text
systemd.unit=rescue.target systemd.setenv=SYSTEMD_SULOGIN_FORCE=1 systemd.mask=pi_temp_humid.service
```

Boot with a keyboard, fix what is needed (e.g. `passwd <user>`), then remove
those parameters again.

## License

MIT
