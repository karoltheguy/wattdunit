"""Finds out which hard drives are spun down.

Asking needs raw drive access, so it can run as its own service (`wattdunit drives`) without a
network. That service writes the answers to a file, which is all the main service reads.
"""

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger("wattdunit")

INTERVAL = 30  # seconds between checks
MAX_AGE = 3 * INTERVAL  # older answers are ignored, for example when the service has stopped


def run_command(*cmd: str) -> str:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=15, check=True, stdin=subprocess.DEVNULL
    ).stdout


def boot_time() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def ask_spun_down(block: Path, dev: Path, run=run_command) -> bool | None:
    """Asks for the power mode, which does not wake the drive. None: no answer."""
    if "/usb" in str(block.resolve()):
        return None  # many USB bridges handle this command badly
    try:
        answer = run("hdparm", "-C", str(dev / block.name))
    except (OSError, subprocess.SubprocessError):
        return None
    if "standby" in answer:
        return True
    return False if "active" in answer or "idle" in answer else None


def read_answer(path: Path, name: str, now: float, last_activity: float) -> bool | None:
    """The drive service's answer for one drive. None: no usable answer."""
    try:
        state = json.loads(path.read_text())
        asked, spun_down = state["time"], state["spun_down"][name]
        if not 0 <= now - asked <= MAX_AGE or not isinstance(spun_down, bool):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    # The drive worked after it was asked, so it is awake whatever the answer was.
    return spun_down and asked > last_activity


class DriveWatcher:
    def __init__(self, path, sys_root="/sys", dev_root="/dev", run=run_command, clock=boot_time):
        self.path = Path(path)
        self.sys = Path(sys_root)
        self.dev = Path(dev_root)
        self.run = run
        self.clock = clock
        self._activity = {}
        self._answered = {}

    def check(self):
        now = self.clock()
        spun_down = {}
        for block in sorted(self.sys.glob("block/sd*")):
            try:
                if (block / "queue/rotational").read_text().strip() != "1":
                    continue
                activity = (block / "stat").read_text()
            except OSError:
                continue  # unplugged
            worked = self._activity.get(block.name) not in (None, activity)
            self._activity[block.name] = activity
            answer = False if worked else ask_spun_down(block, self.dev, self.run)
            spun_down[block.name] = answer
            if self._answered.get(block.name, "new") != answer:
                self._answered[block.name] = answer
                log.info("%s: %s", block.name, {True: "spun down", False: "spinning"}.get(
                    answer, "no answer, counted as idle (USB or SAS drive, or hdparm missing?)"))
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"time": now, "spun_down": spun_down}))
        os.replace(temporary, self.path)  # readers never see half a file

    def loop(self, stop: threading.Event):
        while not stop.is_set():
            self.check()
            stop.wait(INTERVAL)
