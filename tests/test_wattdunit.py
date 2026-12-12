import pytest

from wattdunit.config import ConfigError, parse
from wattdunit.drives import DriveWatcher
from wattdunit.sensors import Sampler, summarize


class Machine:
    """A fake /sys and /proc with a clock we control."""

    def __init__(self, tmp_path):
        self.root = tmp_path
        self.now = 0.0
        self.commands = {}
        self.calls = []

    def write(self, path, value):
        f = self.root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(value) if isinstance(value, bytes) else f.write_text(f"{value}\n")

    def rapl(self, zone, name, energy, wrap=1_000_000_000):
        base = f"sys/class/powercap/{zone}"
        self.write(f"{base}/name", name)
        self.write(f"{base}/energy_uj", energy)
        self.write(f"{base}/max_energy_range_uj", wrap)

    def disk(self, name, rotational=0, rpm=1, form=3, id=None):
        base = f"sys/block/{name}"
        self.write(f"{base}/queue/rotational", rotational)
        self.write(f"{base}/device/model", f"MODEL {name}")
        self.write(f"{base}/device/wwid", id or f"naa.{name}")
        self.write(f"{base}/device/vpd_pgb1",
                   bytes([0, 0xB1, 0, 60]) + rpm.to_bytes(2, "big") + bytes([0, form]))
        self.io(name)

    def io(self, name, reads=0, read_mb=0, busy_ms=0):
        self.write(f"sys/block/{name}/stat",
                   f"{reads} 0 {int(read_mb * 1e6 / 512)} 0 0 0 0 0 0 {busy_ms} 0 0 0 0 0 0 0")

    def hwmon(self, n, driver, pci, **files):
        self.write(f"sys/devices/{pci}/vendor", "x")
        self.write(f"sys/class/hwmon/hwmon{n}/name", driver)
        (self.root / f"sys/class/hwmon/hwmon{n}/device").symlink_to(self.root / f"sys/devices/{pci}")
        for name, value in files.items():
            self.write(f"sys/class/hwmon/hwmon{n}/{name}", value)

    def run(self, *cmd):
        self.calls.append(cmd)
        result = self.commands.get(cmd[0], FileNotFoundError(cmd[0]))
        if isinstance(result, Exception):
            raise result
        return result

    def sampler(self, **config):
        self.cfg = parse(config)
        s = Sampler(self.cfg, self.root / "sys", self.root / "proc", "/dev", self.run,
                    lambda: self.now, self.root / "drives.json")
        s.sample()
        self.now += 10
        return s


@pytest.fixture
def machine(tmp_path):
    m = Machine(tmp_path)
    m.rapl("intel-rapl:0", "package-0", 0)
    return m


def watts(sampler, category):
    return {r.id: r.watts for r in sampler.sample() if r.category == category}


def test_cpu_sockets_add_up_and_nested_zones_are_not_counted_twice(machine):
    machine.rapl("intel-rapl:0:0", "core", 0)
    machine.rapl("intel-rapl:0:1", "dram", 0)
    machine.rapl("intel-rapl:1", "package-1", 0)
    machine.rapl("intel-rapl:2", "psys", 0)
    s = machine.sampler()
    machine.rapl("intel-rapl:0", "package-0", 500_000_000)
    machine.rapl("intel-rapl:0:0", "core", 400_000_000)
    machine.rapl("intel-rapl:0:1", "dram", 30_000_000)
    machine.rapl("intel-rapl:1", "package-1", 200_000_000)
    machine.rapl("intel-rapl:2", "psys", 900_000_000)
    sums = summarize(s.sample(), machine.cfg)
    assert sums["cpu"][1] == pytest.approx(70)
    assert sums["memory"][1] == pytest.approx(3)
    assert sums["total"][1] == pytest.approx(73)


def test_cpu_counter_wraps(machine):
    machine.rapl("intel-rapl:0", "package-0", 900_000_000)
    s = machine.sampler()
    machine.rapl("intel-rapl:0", "package-0", 100_000_000)
    assert watts(s, "cpu") == {"package-0": pytest.approx(20)}


def test_cpu_without_counter_is_estimated_from_load(tmp_path):
    m = Machine(tmp_path)
    m.write("proc/stat", "cpu 0 0 0 0 0 0 0 0 0 0")
    s = m.sampler(cpu={"idle_watts": 10, "max_watts": 50})
    m.write("proc/stat", "cpu 200 0 50 700 50 0 0 0 0 0")
    assert watts(s, "cpu") == {"load": pytest.approx(20)}


def test_unreadable_cpu_makes_the_total_unknown(tmp_path):
    m = Machine(tmp_path)
    m.hwmon(0, "amdgpu", "0000:03:00.0", power1_average=40_000_000, power1_cap=1)
    sums = summarize(m.sampler().sample(), m.cfg)
    assert sums["gpu"][1] == 40
    assert sums["cpu"][1] is None and sums["total"][1] is None


def test_gpus_of_each_brand(machine):
    machine.hwmon(0, "amdgpu", "0000:03:00.0", power1_average=40_000_000, power1_cap=1)
    machine.hwmon(1, "amdgpu", "0000:0c:00.0", power1_input=15_000_000)  # APU: in the CPU value
    machine.hwmon(2, "xe", "0000:04:00.0", energy1_input=0)
    machine.hwmon(3, "k10temp", "0000:00:18.3", power1_input=99_000_000)
    machine.write("sys/bus/pci/drivers/nvidia/0000:05:00.0/vendor", "0x10de")
    machine.commands["nvidia-smi"] = "GPU-a, NVIDIA RTX A2000, 12.50\nGPU-b, NVIDIA K, [N/A]\n"
    s = machine.sampler(gpu={"exclude": ["GPU-b"]})
    machine.write("sys/class/hwmon/hwmon2/energy1_input", 250_000_000)
    assert watts(s, "gpu") == {"0000:03:00.0": 40, "0000:04:00.0": 25, "GPU-a": 12.5}


def test_sleeping_gpu_uses_nothing(machine):
    machine.hwmon(0, "amdgpu", "0000:03:00.0", power1_average="", power1_cap=1)
    machine.write("sys/devices/0000:03:00.0/power/runtime_status", "suspended")
    assert watts(machine.sampler(), "gpu") == {"0000:03:00.0": 0}


def test_nvidia_card_without_nvidia_smi_is_reported(machine):
    machine.write("sys/bus/pci/drivers/nvidia/0000:05:00.0/vendor", "0x10de")
    assert watts(machine.sampler(), "gpu") == {"nvidia": None}


def test_hard_drive_idle_busy_and_spun_down(machine):
    machine.disk("sda", rotational=1, rpm=7200, form=2)
    s = machine.sampler()
    machine.commands["hdparm"] = "/dev/sda:\n drive state is:  active/idle\n"
    assert watts(s, "drives") == {"naa.sda": 5.0}

    machine.now += 10
    machine.commands["hdparm"] = "/dev/sda:\n drive state is:  standby\n"
    assert watts(s, "drives") == {"naa.sda": 0.8}

    machine.now += 10
    machine.calls.clear()
    machine.io("sda", reads=100, busy_ms=5000)
    assert watts(s, "drives") == {"naa.sda": pytest.approx(6.25)}
    assert machine.calls == []  # a drive that just worked is not asked


@pytest.mark.parametrize("rpm, form, idle", [(5400, 2, 3.5), (5400, 3, 0.8), (15000, 3, 4.0),
                                             (0, 0, 5.0)])
def test_hard_drive_profile_follows_rpm_and_size(machine, rpm, form, idle):
    machine.disk("sda", rotational=1, rpm=rpm, form=form)
    assert watts(machine.sampler(), "drives") == {"naa.sda": idle}


def test_ssd_follows_throughput_and_overrides(machine):
    machine.disk("sda")
    machine.disk("sdb")
    machine.disk("sdc")
    s = machine.sampler(drive=[{"match": "MODEL sdb", "idle_watts": 1, "active_watts": 5},
                               {"match": "sdc", "exclude": True}])
    machine.io("sda", read_mb=2750)  # 275 MB/s is half of what SATA can do
    machine.io("sdb", read_mb=2750)
    assert watts(s, "drives") == {"naa.sda": pytest.approx(1.75, abs=0.01),
                                  "naa.sdb": pytest.approx(3, abs=0.01)}


def test_virtual_and_duplicate_drives_are_skipped(machine):
    machine.disk("sda", id="same")
    machine.disk("sdb", id="same")
    machine.disk("vda")
    machine.write("sys/block/zram0/stat", "0")
    assert list(watts(machine.sampler(), "drives")) == ["same"]


def test_base_watts_and_psu_efficiency(machine):
    s = machine.sampler(server={"base_watts": 20, "psu_efficiency": 0.8})
    machine.rapl("intel-rapl:0", "package-0", 600_000_000)
    assert summarize(s.sample(), machine.cfg)["total"][1] == pytest.approx(100)


@pytest.mark.parametrize("data", [
    {"mqqt": {}},
    {"mqtt": {"hots": "x"}},
    {"mqtt": {"port": "1883"}},
    {"server": {"interval": 0}},
    {"server": {"psu_efficiency": 90}},
    {"cpu": {"max_watts": -5}},
    {"drive": {"match": "sda"}},
    {"drive": [{"idle_watts": 1}]},
])
def test_bad_config_is_rejected(data):
    with pytest.raises(ConfigError):
        parse(data)


def test_unquoted_password_is_not_shown():
    with pytest.raises(ConfigError) as error:
        parse({"mqtt": {"password": 48151623}})
    assert "48151623" not in str(error.value)


def test_failed_spin_down_check_is_visible(machine):
    machine.disk("sda", rotational=1, rpm=7200, form=2)
    s = machine.sampler()
    drive = next(r for r in s.sample() if r.category == "drives")
    assert drive.watts == 5.0 and "spin-down not checked" in drive.note


@pytest.fixture
def watched(machine):
    """A hard drive, the drive service, and a main service that cannot ask the drive itself."""
    machine.disk("sda", rotational=1, rpm=7200, form=2)
    machine.disk("sdb")  # an SSD is never asked
    answers = {"hdparm": " drive state is:  standby\n"}
    asked = []

    def ask(*cmd):
        asked.append(cmd[-1])
        return answers["hdparm"]

    watcher = DriveWatcher(machine.root / "drives.json", machine.root / "sys", "/dev", ask,
                           lambda: machine.now)
    sampler = machine.sampler()
    return machine, watcher, sampler, asked


def hdd(sampler):
    return watts(sampler, "drives")["naa.sda"]


def test_drive_service_reports_spun_down_drive(watched):
    machine, watcher, sampler, asked = watched
    watcher.check()
    assert asked == ["/dev/sda"]
    assert hdd(sampler) == 0.8


def test_old_answer_from_drive_service_falls_back_to_idle(watched):
    machine, watcher, sampler, _ = watched
    watcher.check()
    machine.now += 91
    assert hdd(sampler) == 5.0


def test_drive_that_woke_up_after_the_answer_is_not_spun_down(watched):
    machine, watcher, sampler, asked = watched
    watcher.check()
    machine.now += 10
    machine.io("sda", reads=5)
    assert hdd(sampler) == 5.0
    machine.now += 10
    assert hdd(sampler) == 5.0  # quiet again, but the answer predates the activity

    machine.now += 10
    asked.clear()
    watcher.check()
    assert asked == []  # it worked since the last check, so it is not asked
    machine.now += 30
    watcher.check()
    assert asked == ["/dev/sda"] and hdd(sampler) == 0.8


@pytest.mark.parametrize("content", ["", "{}", "[]", '{"time": "x", "spun_down": {"sda": true}}'])
def test_damaged_drive_file_falls_back_to_idle(watched, content):
    machine, _, sampler, _ = watched
    machine.write("drives.json", content)
    assert hdd(sampler) == 5.0
