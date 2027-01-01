#!/usr/bin/env bash
set -euo pipefail

# Installs the service that reports phone calls, on the computer that runs callblocker.
# Usage: sudo ./scripts/install_call_events.sh ADDRESS...
#   ADDRESS   IP address that may ask for the calls: every address of the kiosk
# The missed calls come from a Fritzbox when /etc/call-events/fritz.pass holds the password of its
# user "kiosk" (or FRITZ_USER). FRITZ_ADDRESS names the Fritzbox, otherwise it is the router.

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
if [[ -f /etc/call-events/fritz.pass ]]; then
  FRITZ_ADDRESS="${FRITZ_ADDRESS:-$(ip -4 route show default | awk '{print $3; exit}')}"
  cat >/etc/systemd/system/call-events.service.d/fritz.conf <<EOF
[Service]
IPAddressAllow=$FRITZ_ADDRESS
Environment=FRITZ=http://$FRITZ_ADDRESS:49000
Environment=FRITZ_USER=${FRITZ_USER:-kiosk}
LoadCredential=fritz.pass:/etc/call-events/fritz.pass
EOF
fi
systemctl daemon-reload
systemctl enable call-events.service
systemctl restart call-events.service
echo "Installed: http://$(hostname):8089/calls"
