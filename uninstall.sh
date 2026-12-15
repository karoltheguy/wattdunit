#!/bin/sh
# Removes what install.sh installed, and the server's device from Home Assistant.
# Settings in /etc/wattdunit are kept, unless you run it with --purge.
set -u

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this as root: sudo $0 ${1:-}" >&2
    exit 1
fi
purge=no
case "${1:-}" in
    "") ;;
    --purge) purge=yes ;;
    *) echo "Usage: sudo $0 [--purge]" >&2; exit 1 ;;
esac

echo "Stopping the services..."
systemctl disable --now wattdunit wattdunit-drives 2>/dev/null

# Only once the service has stopped, or it would announce itself again.
if [ -x /opt/wattdunit/venv/bin/wattdunit ] && [ -e /etc/wattdunit/config.toml ]; then
    echo "Removing the device from Home Assistant..."
    if ! /opt/wattdunit/venv/bin/wattdunit forget -c /etc/wattdunit/config.toml; then
        echo "Delete the device by hand: Settings > Devices & services > MQTT." >&2
    fi
fi

rm -f /etc/systemd/system/wattdunit.service /etc/systemd/system/wattdunit-drives.service
systemctl daemon-reload
systemctl reset-failed wattdunit wattdunit-drives 2>/dev/null
rm -rf /opt/wattdunit

if [ $purge = yes ]; then
    rm -rf /etc/wattdunit
    echo "Uninstalled, settings included."
else
    echo "Uninstalled. Your settings, including the MQTT password, are still in /etc/wattdunit."
    echo "To remove them too, run: sudo $0 --purge"
fi
