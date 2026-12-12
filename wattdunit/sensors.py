"""Reads CPU, memory and GPU power, and estimates drive power, from the Linux kernel."""

import csv
import subprocess
import time
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from .config import Config

MEASURED = "measured"
ESTIMATED = "estimated"

# Typical watts as (standby, idle, active). Datasheet values can be set per drive in config.
HDD_35_FAST = (0.8, 5.0, 7.5)  # 3.5", 7200 rpm and up
HDD_35_SLOW = (0.5, 3.5, 5.5)  # 3.5", 5400/5900 rpm
HDD_25_FAST = (0.8, 4.0, 7.0)  # 2.5", 10k/15k rpm
HDD_25_SLOW = (0.2, 0.8, 2.2)  # 2.5", 5400/7200 rpm
SSD_SATA = (0.5, 0.5, 3.0)
SSD_NVME = (0.8, 0.8, 6.0)
FLASH_CARD = (0.1, 0.1, 0.5)  # SD card or eMMC

# Read MB/s, write MB/s and IOPS at which an SSD is considered fully busy.
SSD_SATA_LIMITS = (550, 500, 90_000)
SSD_NVME_LIMITS = (3500, 3000, 500_000)
FLASH_CARD_LIMITS = (90, 60, 4_000)

VIRTUAL_DRIVES = ("sr", "vd", "xvd", "nbd", "rbd", "fd")


@dataclass(frozen=True)
class Reading:
    category: str  # cpu, memory, gpu or drives
    id: str  # stable across reboots
    name: str
    watts: float | None  # None: the device exists but could not be read
    method: str
    note: str = ""


def _read(path: Path) -> str:
    return path.read_text().strip()


def _read_or(path: Path, default: str = "") -> str:
    try:
        return _read(path)
    except (OSError, UnicodeDecodeError):
        return default


def _explain(e: Exception) -> str:
    if isinstance(e, PermissionError):
        return "permission denied, needs root"
    return getattr(e, "strerror", None) or str(e)


def _run(*cmd: str) -> str:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=15, check=True, stdin=subprocess.DEVNULL
    ).stdout


class Sampler:
    """Most values are averages since the previous sample, so call sample() once to prime it."""

    def __init__(self, cfg: Config, sys_root="/sys", proc_root="/proc", dev_root="/dev",
                 run=_run, clock=lambda: time.clock_gettime(time.CLOCK_BOOTTIME)):
        self.cfg = cfg
        self.sys = Path(sys_root)
        self.proc = Path(proc_root)
        self.dev = Path(dev_root)
        self.run = run
        self.clock = clock
        self._previous = {}

    def sample(self) -> list[Reading]:
        return [*self._cpu(), *self._gpu_sysfs(), *self._gpu_nvidia(), *self._drives()]

    def _since_last(self, key: str, values: tuple):
        """Returns (seconds, deltas) since the last call for this key, or None the first time."""
        now = self.clock()
        before = self._previous.get(key)
        self._previous[key] = (now, values)
        if before is None or now <= before[0]:
            return None
        return now - before[0], tuple(a - b for a, b in zip(values, before[1]))

    def _energy_watts(self, key: str, path: Path, wrap: int | None = None) -> float | None:
        change = self._since_last(key, (int(_read(path)),))
        if change is None:
            return None
        seconds, (microjoules,) = change
        if microjoules < 0:
            if not wrap:
                return None
            microjoules += wrap
        return microjoules / 1e6 / seconds

    # --- CPU and memory

    def _cpu(self):
        zones = []
        for zone in sorted(self.sys.glob("class/powercap/intel-rapl:*")):
            kind = _read_or(zone / "name")
            # Other zones (core, uncore, psys) overlap with the package and would count twice.
            if kind.startswith("package"):
                zones.append((zone, "cpu", kind, f"CPU {kind.removeprefix('package-')}"))
            elif kind == "dram":
                socket = zone.name.split(":")[1]
                zones.append((zone, "memory", f"dram-{socket}", f"Memory {socket}"))
        if not any(category == "cpu" for _, category, _, _ in zones):
            yield self._cpu_from_load()
        for zone, category, id, name in zones:
            watts, note = None, ""
            try:
                wrap = int(_read(zone / "max_energy_range_uj"))
                watts = self._energy_watts(f"rapl:{id}", zone / "energy_uj", wrap)
            except (OSError, ValueError) as e:
                note = _explain(e)
            yield Reading(category, id, name, watts, MEASURED, note)

    def _cpu_from_load(self) -> Reading:
        idle, peak = self.cfg.cpu.idle_watts, self.cfg.cpu.max_watts
        watts, note = None, ""
        if not peak:
            note = "no power counter on this CPU: set idle_watts and max_watts under [cpu]"
        else:
            # user nice system idle iowait irq softirq steal (guest time is already in user)
            ticks = [int(v) for v in _read(self.proc / "stat").splitlines()[0].split()[1:9]]
            change = self._since_last("cpu-load", (sum(ticks), ticks[3] + ticks[4]))
            if change and change[1][0] > 0:
                total, unused = change[1]
                watts = idle + (peak - idle) * min(1, max(0, 1 - unused / total))
        return Reading("cpu", "load", "CPU", watts, ESTIMATED, note)

    # --- GPU

    def _gpu_sysfs(self):
        """AMD, Intel discrete and nouveau cards, through their hwmon sensors."""
        for hwmon in sorted(self.sys.glob("class/hwmon/hwmon*")):
            driver = _read_or(hwmon / "name")
            if driver not in ("amdgpu", "nouveau", "i915", "xe"):
                continue
            device = (hwmon / "device").resolve()
            if self._gpu_excluded(device.name):
                continue
            # AMD APUs have no power cap, and their reading is already in the CPU package.
            if (driver == "amdgpu" and not (hwmon / "power1_cap").exists()
                    and not self.cfg.gpu.include_integrated):
                continue

            sensor = next((hwmon / f for f in ("power1_average", "power1_input",
                                               "energy1_input", "energy2_input")
                           if (hwmon / f).exists()), None)
            if sensor is None:
                continue
            brand = {"amdgpu": "AMD", "nouveau": "NVIDIA"}.get(driver, "Intel")
            name = _read_or(device / "product_name") or f"{brand} GPU {device.name}"
            watts, note = None, ""
            try:
                if _read_or(device / "power/runtime_status") == "suspended":
                    watts = 0.0  # powered down; reading the sensor would fail
                elif sensor.name.startswith("energy"):
                    watts = self._energy_watts(f"gpu:{device.name}", sensor)
                else:
                    watts = int(_read(sensor)) / 1e6
            except (OSError, ValueError) as e:
                note = _explain(e)
            yield Reading("gpu", device.name, name, watts, MEASURED, note)

    def _gpu_nvidia(self):
        if not any(self.sys.glob("bus/pci/drivers/nvidia/*:*:*.*")):
            return
        try:
            output = self.run("nvidia-smi", "--query-gpu=uuid,name,power.draw",
                              "--format=csv,noheader,nounits")
        except FileNotFoundError:
            yield Reading("gpu", "nvidia", "NVIDIA GPU", None, MEASURED,
                          "nvidia-smi not found: see the NVIDIA section of the README")
            return
        except (OSError, subprocess.SubprocessError) as e:
            yield Reading("gpu", "nvidia", "NVIDIA GPU", None, MEASURED, f"nvidia-smi: {e}")
            return
        for row in csv.reader(output.splitlines(), skipinitialspace=True):
            if len(row) != 3 or self._gpu_excluded(row[0]):
                continue
            uuid, name, power = row
            try:
                yield Reading("gpu", uuid, name, float(power), MEASURED)
            except ValueError:
                yield Reading("gpu", uuid, name, None, MEASURED,
                              f"card does not report power ({power}); add its id to [gpu] exclude")

    def _gpu_excluded(self, id: str) -> bool:
        return any(fnmatch(id, pattern) for pattern in self.cfg.gpu.exclude)

    # --- Drives

    def _drives(self):
        seen = set()
        for block in sorted(self.sys.glob("block/*")):
            # Only physical drives have a device link; partitions, RAID, LVM and zram do not.
            if (not (block / "device").exists() or block.name.startswith(VIRTUAL_DRIVES)
                    or _read_or(block / "hidden") == "1"):
                continue
            try:
                reading = self._drive(block)
            except (OSError, ValueError, IndexError) as e:
                if not block.exists():
                    continue  # unplugged while we were reading it
                reading = Reading("drives", block.name, block.name, None, ESTIMATED, _explain(e))
            # The same id twice is one drive: a second path to it, or an eMMC boot area.
            if reading and reading.id not in seen:
                seen.add(reading.id)
                yield reading

    def _drive(self, block: Path) -> Reading | None:
        model = " ".join(_read_or(block / "device/model").split())
        id = (_read_or(block / "wwid") or _read_or(block / "device/wwid")
              or _read_or(block / "device/serial") or block.name)
        id = " ".join(id.split())
        override = next((d for d in self.cfg.drive
                         if any(fnmatch(v, d.match) for v in (block.name, model, id))), None)
        if override and override.exclude:
            return None

        hdd = False
        if block.name.startswith("nvme"):
            kind, profile, limits = "NVMe", SSD_NVME, SSD_NVME_LIMITS
        elif block.name.startswith("mmcblk"):
            kind, profile, limits = "SD/eMMC", FLASH_CARD, FLASH_CARD_LIMITS
        elif _read(block / "queue/rotational") == "1":
            hdd = True
            kind, profile = self._hdd_profile(block)
        else:
            kind, profile, limits = "SSD", SSD_SATA, SSD_SATA_LIMITS
        if override:
            chosen = (override.standby_watts, override.idle_watts, override.active_watts)
            profile = tuple(d if c is None else c for c, d in zip(chosen, profile))
        standby, idle, active = profile

        s = [int(v) for v in _read(block / "stat").split()]
        s += [0] * (17 - len(s))  # older kernels lack the discard and flush columns
        # reads, writes, sectors read, sectors written, busy ms, discards + flushes
        change = self._since_last(f"drive:{block.name}:{id}", (s[0], s[4], s[2], s[6], s[9], s[11] + s[15]))
        load, touched = 0.0, False
        if change:
            seconds, (reads, writes, sectors_in, sectors_out, busy_ms, other) = change
            touched = any((reads, writes, other, busy_ms))
            if hdd:
                load = busy_ms / 1000 / seconds
            else:
                # "Busy" time is misleading for SSDs, which serve many requests at once.
                max_read, max_write, max_iops = limits
                megabytes = 512 / 1e6 / seconds  # sysfs sectors are always 512 bytes
                load = (sectors_in * megabytes / max_read + sectors_out * megabytes / max_write
                        + (reads + writes) / seconds / max_iops)
            load = min(1.0, max(0.0, load))

        state = f"{load:.0%} load"
        watts = idle + (active - idle) * load
        if hdd and not touched:
            spun_down = self._is_spun_down(block)
            if spun_down:
                watts, state = standby, "spun down"
            elif spun_down is None:
                state += ", spin-down not checked"
        return Reading("drives", id, f"{model or 'Drive'} ({block.name})", watts, ESTIMATED,
                       f"{kind}, {state}")

    @staticmethod
    def _hdd_profile(block: Path):
        """Rotation speed and size come from the drive's SCSI 'block device characteristics'."""
        rpm = form = 0
        try:
            page = (block / "device/vpd_pgb1").read_bytes()
            rpm, form = int.from_bytes(page[4:6], "big"), page[7] & 0x0F
        except (OSError, IndexError):
            pass
        small = form in (3, 4, 5)  # 2.5", 1.8" and smaller
        if small:
            profile = HDD_25_FAST if rpm >= 10_000 else HDD_25_SLOW
        else:
            profile = HDD_35_SLOW if 1 < rpm < 7200 else HDD_35_FAST
        label = f'HDD {"2.5" if small else "3.5"}" {rpm if rpm > 1 else "unknown"} rpm'
        return label, profile

    def _is_spun_down(self, block: Path) -> bool | None:
        """Asks for the power mode, which does not wake the drive. None: no answer."""
        if "/usb" in str(block.resolve()):
            return None  # many USB bridges handle this command badly
        try:
            answer = self.run("hdparm", "-C", str(self.dev / block.name))
        except (OSError, subprocess.SubprocessError):
            return None
        if "standby" in answer:
            return True
        return False if "active" in answer or "idle" in answer else None


def summarize(readings: list[Reading], cfg: Config) -> dict[str, tuple[str, float | None]]:
    """Maps a sensor key to (name, watts): the total, one per category, and each device.

    A sum with an unreadable device is None: showing a lower number would be wrong.
    """
    def add(group):
        values = [r.watts for r in group]
        return None if None in values else sum(values)

    parts = add(readings)
    if parts is not None:
        parts = (parts + cfg.server.base_watts) / cfg.server.psu_efficiency
    result = {"total": ("Total power", parts)}
    for category, label in (("cpu", "CPU"), ("memory", "Memory"), ("gpu", "GPU"),
                            ("drives", "Drives")):
        group = [r for r in readings if r.category == category]
        if not group:
            continue
        result[category] = (f"{label} power", add(group))
        if len(group) > 1:
            for r in group:
                result[f"{category}_{r.id}"] = (f"{r.name} power", r.watts)
    return result
