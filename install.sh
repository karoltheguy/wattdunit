#!/bin/sh
# Installs wattdunit as a systemd service, without a container. Run it again to update.
# It makes a venv in /opt/wattdunit with its own Python.
set -eu

src=$(cd "$(dirname "$0")" && pwd)
dir=/opt/wattdunit
config=/etc/wattdunit/config.toml
units=/etc/systemd/system

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this as root: sudo $0" >&2
    exit 1
fi
if ! command -v systemctl >/dev/null; then
    echo "This needs systemd. Use the container instead, see README.md." >&2
    exit 1
fi

trap '[ $? -eq 0 ] || echo "INSTALL FAILED, see the error above." >&2' EXIT

mkdir -p "$dir/bin" /etc/wattdunit

# uv downloads Python. Use the installed one, or fetch a private copy.
uv=$(command -v uv || echo "$dir/bin/uv")
if [ ! -x "$uv" ]; then
    echo "Downloading uv..."
    curl -LsSf https://astral.sh/uv/install.sh -o "$dir/uv-install.sh"
    UV_UNMANAGED_INSTALL="$dir/bin" sh "$dir/uv-install.sh"
fi
# Fedora's uv package does not download Python unless told to.
export UV_PYTHON_INSTALL_DIR="$dir/python" UV_PYTHON_DOWNLOADS=automatic UV_NO_CACHE=1
"$uv" venv --allow-existing --managed-python --python 3.14 "$dir/venv"
"$uv" pip install --python "$dir/venv" --reinstall "$src"

ready=yes
if [ ! -e "$config" ]; then
    if [ -e "$src/config.toml" ]; then
        install -m 600 "$src/config.toml" "$config"
    else
        install -m 600 "$src/config.example.toml" "$config"
        ready=no
    fi
fi

# On an update, leave the drive service off if it was turned off.
drives=yes
if [ -e "$units/wattdunit-drives.service" ] && ! systemctl -q is-enabled wattdunit-drives; then
    drives=no
fi
install -m 644 "$src/wattdunit.service" "$src/wattdunit-drives.service" "$units"
if command -v restorecon >/dev/null; then
    restorecon -R "$dir" "$units"/wattdunit*.service /etc/wattdunit  # SELinux labels
fi
systemctl daemon-reload
systemctl enable wattdunit
if [ $drives = yes ]; then
    systemctl enable wattdunit-drives
    systemctl restart wattdunit-drives
    if ! command -v hdparm >/dev/null; then
        echo "Note: install hdparm to detect hard drives that are spun down."
    fi
fi

if [ $ready = yes ]; then
    systemctl restart wattdunit
    echo "Started. See the log with: journalctl -u wattdunit"
else
    echo "Now set your MQTT broker in $config, then run: systemctl start wattdunit"
fi
