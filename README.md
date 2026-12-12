# 🔍 wattdunit

**You don't need a kilowatt or power meter to monitor your power usage through Home Assistant.**

[![container](https://github.com/karoltheguy/wattdunit/actions/workflows/container.yml/badge.svg)](https://github.com/karoltheguy/wattdunit/actions/workflows/container.yml)

Wattdunit is a small container that reports a Linux server's power use, in watts, to
[Home Assistant](https://www.home-assistant.io/). It finds the CPUs, GPUs and drives by itself, and
the sensors appear in Home Assistant through MQTT discovery. No smart plug needed.

```text
$ docker compose run --rm wattdunit detect
cpu        60.2 W  measured   CPU 0
gpu        39.0 W  measured   AMD GPU 0000:03:00.0
drives      0.8 W  estimated  Example NVMe 500GB (nvme0n1)  [NVMe, 0% load]
drives      5.0 W  estimated  Example HDD 4TB (sda)  [HDD 3.5" 7200 rpm, 0% load]

total     105.0 W  (base_watts 0, psu_efficiency 1)
```

(Device ids left out.)

## The suspects

| Part | Source | Accuracy |
| --- | --- | --- |
| CPU (each socket) | RAPL energy counters, Intel and AMD | reported by the CPU |
| CPU without RAPL (ARM, virtual machines) | load between your `idle_watts` and `max_watts` | estimate |
| Memory | RAPL, on CPUs that expose it (mostly Intel servers) | reported by the CPU |
| GPU: AMD, Intel Arc | kernel sensors | reported by the card |
| GPU: NVIDIA | `nvidia-smi` | reported by the card |
| Drives | type, rpm, size and activity | estimate |

So far it has been run on an AMD CPU and GPU. NVIDIA and Intel support is covered by tests with
simulated hardware only; reports are welcome.

## Quick start

You need:

- Docker with Compose on the server, or [Podman](#podman), or [no container at all](#without-a-container)
- an MQTT broker connected to Home Assistant, such as the Mosquitto add-on with the MQTT integration

Images are built for `amd64` and `arm64`.

1. Download the two files:

   ```sh
   mkdir wattdunit && cd wattdunit
   curl -fLO https://raw.githubusercontent.com/karoltheguy/wattdunit/main/compose.yaml
   curl -fL -o config.toml https://raw.githubusercontent.com/karoltheguy/wattdunit/main/config.example.toml
   chmod 600 config.toml
   ```

2. Set the MQTT `host`, `username` and `password` in `config.toml`. Use an IP address as `host`:
   names ending in `.local` often do not resolve inside containers.

   Then make root its owner. The container runs as root but without the right to read other users'
   private files:

   ```sh
   sudo chown root config.toml
   ```

3. Check what is detected. This does not contact the broker:

   ```sh
   sudo docker compose run --rm wattdunit detect
   ```

4. Start it:

   ```sh
   sudo docker compose up -d
   ```

The server then appears in Home Assistant under **Settings > Devices & services > MQTT**. If it
does not, `sudo docker compose logs` gives the reason.

To update, run `sudo docker compose pull`, then `sudo docker compose up -d`.

### NVIDIA

Install the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html),
download [`compose.nvidia.yaml`](compose.nvidia.yaml) next to `compose.yaml`, and add it to each
command:

```sh
sudo docker compose -f compose.yaml -f compose.nvidia.yaml up -d
```

### Podman

Use `sudo podman compose` instead. It must run as root: rootless containers cannot read the CPU
counters. Compose has to be installed system-wide, not with `pip --user`, and containers only start
at boot once this service is enabled (Fedora shown):

```sh
sudo dnf install podman-compose
sudo systemctl enable podman-restart.service
```

## Without a container

For servers with systemd. The installed Python version does not matter: the script makes a venv in
`/opt/wattdunit` with its own Python, downloaded by [uv](https://docs.astral.sh/uv/). It needs `git`
and `curl`.

```sh
git clone https://github.com/karoltheguy/wattdunit.git
cd wattdunit
sudo ./install.sh
sudo nano /etc/wattdunit/config.toml   # set the MQTT host, username and password
sudo systemctl restart wattdunit
sudo journalctl -u wattdunit
```

It starts again at boot. Run either the container or the service on a server, not both.

- **See what is detected:**
  `sudo /opt/wattdunit/venv/bin/wattdunit detect -c /etc/wattdunit/config.toml`
- **Update:** `git pull`, then `sudo ./install.sh`. Your settings are kept.
- **Remove:** see [Uninstall](#uninstall).

### Spun-down hard drives

Install `hdparm` and the service also detects hard drives that are asleep. This is done by a second
service, `wattdunit-drives`, which has raw drive access but no network. It asks inactive drives for
their state every 30 seconds, which does not wake them, and leaves the answers in a file for the
main service, which has no drive access itself.

If it gets no answer, the drive counts as idle. That is always so for SAS and USB hard drives. To
turn the check off, run `sudo systemctl disable --now wattdunit-drives`; updates leave it off.

## Sensors

There is one sensor for total power and one each for CPU, memory, GPU and drives, where present.
If there are several devices of one kind, each also gets its own sensor.

If a device is found but cannot be read, its sensor and the total show *unknown* instead of a
total that is too low.

For the Energy dashboard, which counts kWh, add an *Integral* helper in Home Assistant on the total
power sensor, with metric prefix `k` and time unit hours.

## Configuration

Only the MQTT settings are required. [`config.example.toml`](config.example.toml) describes every
option.

### Getting the total closer to the wall

By default the total is only the parts listed above. The motherboard, fans and power supply losses
cannot be read by software. To include them, set these under `[server]`:

- `psu_efficiency`: about 0.85 to 0.92 for most supplies
- `base_watts`: with a plug-in meter and the server idle,
  `meter reading x psu_efficiency - detected total`, where the detected total is taken with
  `base_watts = 0` and `psu_efficiency = 1`

### How drives are estimated

Drives rarely report their power, so typical values, in watts, are scaled by activity:

| Drive | Spun down | Idle | Active |
| --- | --- | --- | --- |
| 3.5" HDD, 7200 rpm | 0.8 | 5.0 | 7.5 |
| 3.5" HDD, under 7200 rpm | 0.5 | 3.5 | 5.5 |
| 2.5" HDD, 10k/15k rpm | 0.8 | 4.0 | 7.0 |
| 2.5" HDD, slower | 0.2 | 0.8 | 2.2 |
| SATA/SAS SSD | | 0.5 | 3.0 |
| NVMe | | 0.8 | 6.0 |
| SD/eMMC | | 0.1 | 0.5 |

Hard drives scale with the time they are busy, SSDs with throughput and IOPS. A hard drive with no
activity counts as idle, unless it is known to be asleep: the systemd service
[detects that](#spun-down-hard-drives), and for the container [it is optional](#spin-down-detection-in-the-container).

For better numbers, use your drive's datasheet values. One entry covers every drive of that model:

```toml
[[drive]]
match = "WDC WD40*"
standby_watts = 0.4  # example values
idle_watts = 3.3
active_watts = 4.8
```

### Spin-down detection in the container

A spun-down hard drive uses about 3 to 4 W less than an idle one. Wattdunit can ask a drive for its
state, which does not wake it. This is off by default because it needs raw drive access: **anyone
who took over the container could read or damage all data on your `sd*` drives.**

If your drives spin down and you accept that, download [`compose.hdd.yaml`](compose.hdd.yaml) next
to `compose.yaml` and add it to each command:

```sh
sudo docker compose -f compose.yaml -f compose.hdd.yaml up -d
```

SAS and USB hard drives do not support the check here and always count as idle.

## Uninstall

**The systemd service:**

```sh
sudo systemctl disable --now wattdunit wattdunit-drives
sudo rm /etc/systemd/system/wattdunit.service /etc/systemd/system/wattdunit-drives.service
sudo systemctl daemon-reload
sudo rm -r /opt/wattdunit   # the program and its private Python
sudo rm -r /etc/wattdunit   # your settings, including the MQTT password
```

**The container**, from the folder with `compose.yaml`:

```sh
sudo docker compose down --rmi all
```

Then delete that folder, which holds your `config.toml`.

**In Home Assistant**, the device stays behind as *unavailable*. Open it under **Settings > Devices &
services > MQTT** and choose **Delete** from its menu. If you made an MQTT user only for wattdunit,
delete that too.

## Container access

By default the container runs as root with every Linux capability dropped and a read-only
filesystem. From the server it sees `/sys` (read-only), `config.toml` and the host network. It has
no access to your drives' contents.

## Development

Needs Python 3.11 or newer.

```sh
pip install . pytest
python3 -m pytest
sudo python3 -B -m wattdunit detect -c config.example.toml   # run without a container
docker build -t ghcr.io/karoltheguy/wattdunit:latest .       # build the image locally
```

Every push to `main` is tested and published as `latest`. Tags such as `v1.0.0` publish versioned
images.

## License

Copyright (C) 2026 karoltheguy. Licensed under the [GNU General Public License v3.0](LICENSE): you
may use, change and share it, but if you distribute it or a modified version, you must do so under
the same license and make the source code available. It comes without any warranty.
