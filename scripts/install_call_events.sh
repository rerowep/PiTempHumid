#!/usr/bin/env bash
set -euo pipefail

# Installs the service that reports phone calls, on the computer that runs callblocker.
# Usage: sudo ./scripts/install_call_events.sh ADDRESS...
#   ADDRESS   IP address that may ask for the calls: every address of the kiosk

SRC="$(cd "$(dirname "$0")/../packaging/calls" && pwd)"

if [[ $# -eq 0 ]]; then
  echo "Name the IP addresses of the kiosk" >&2
  exit 2
fi
if [[ $EUID -ne 0 ]]; then
  echo "Please run with sudo" >&2
  exit 1
fi

install -m 755 "$SRC/call-events" /usr/local/sbin/
install -m 644 "$SRC/call-events.service" /etc/systemd/system/
mkdir -p /etc/systemd/system/call-events.service.d
printf '[Service]\nIPAddressAllow=%s\n' "$*" >/etc/systemd/system/call-events.service.d/allow.conf
systemctl daemon-reload
systemctl enable call-events.service
systemctl restart call-events.service
echo "Installed: http://$(hostname):8089/calls"
