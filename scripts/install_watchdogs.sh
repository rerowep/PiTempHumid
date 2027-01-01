#!/usr/bin/env bash
set -euo pipefail

# Installs the Wi-Fi and Bluetooth watchdogs as systemd timers.
# Usage: sudo ./scripts/install_watchdogs.sh [--wifi-off FROM TO]
#   --wifi-off FROM TO   full hours in which the Wi-Fi is switched off on purpose

SRC="$(cd "$(dirname "$0")/../packaging/watchdogs" && pwd)"
SETTINGS=/etc/default/wifi-watchdog
OFF_FROM=0
OFF_TO=0
REWRITE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --wifi-off)
      if [[ ! "${2:-}" =~ ^(1?[0-9]|2[0-3])$ || ! "${3:-}" =~ ^(1?[0-9]|2[0-3])$ ]]; then
        echo "--wifi-off needs two hours from 0 to 23, e.g. --wifi-off 1 6" >&2
        exit 2
      fi
      OFF_FROM="$2"
      OFF_TO="$3"
      REWRITE=1
      shift 3
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "Please run with sudo" >&2
  exit 1
fi

if [[ ! -f "$SETTINGS" || "$REWRITE" -eq 1 ]]; then
  connection="$(nmcli -g GENERAL.CONNECTION device show wlan0)"
  if [[ -z "$connection" ]]; then
    echo "wlan0 is not connected: connect the Wi-Fi first" >&2
    exit 1
  fi
  printf 'WIFI_CONNECTION="%s"\nWIFI_OFF_FROM=%s\nWIFI_OFF_TO=%s\n' "$connection" "$OFF_FROM" "$OFF_TO" >"$SETTINGS"
  # let NetworkManager itself try again without limit, too
  nmcli connection modify "$connection" connection.autoconnect-retries 0
fi

install -m 755 "$SRC/wifi-watchdog" "$SRC/bluetooth-watchdog" /usr/local/sbin/
install -m 644 "$SRC"/*.service "$SRC"/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now wifi-watchdog.timer bluetooth-watchdog.timer
echo "Watchdogs installed. Use 'systemctl list-timers' to check."
