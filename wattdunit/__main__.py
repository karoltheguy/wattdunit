import argparse
import logging
import os
import signal
import sys
import threading

from .config import Config, ConfigError, load
from .drives import DriveWatcher
from .sensors import Sampler, summarize

log = logging.getLogger("wattdunit")


SYS = os.environ.get("WATTDUNIT_SYS", "/sys")
DEV = os.environ.get("WATTDUNIT_DEV", "/dev")
DRIVES_FILE = os.environ.get("WATTDUNIT_DRIVES", "/run/wattdunit/drives.json")


def make_sampler(cfg: Config) -> Sampler:
    return Sampler(cfg, sys_root=SYS, dev_root=DEV, drives_file=DRIVES_FILE)


def stop_on_signal() -> threading.Event:
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    return stop


def detect(cfg: Config, seconds: float):
    """Shows what was found, without needing MQTT."""
    sampler = make_sampler(cfg)
    sampler.sample()
    threading.Event().wait(seconds)
    readings = sampler.sample()

    def show(watts):
        return "unknown" if watts is None else f"{watts:.1f} W"

    for r in readings:
        print(f"{r.category:<7} {show(r.watts):>9}  {r.method:<9}  {r.name}"
              + (f"  [{r.note}]" if r.note else ""))
        print(f"{'':<30}id: {r.id}")
    total = summarize(readings, cfg)["total"][1]
    print(f"\ntotal   {show(total):>9}  (base_watts {cfg.server.base_watts:g}, "
          f"psu_efficiency {cfg.server.psu_efficiency:g})")


def run(cfg: Config):
    from .mqtt import Publisher

    if not cfg.mqtt.host:
        raise ConfigError("set the MQTT broker address: host under [mqtt]")
    stop = stop_on_signal()
    sampler = make_sampler(cfg)
    publisher = Publisher(cfg)
    publisher.start()
    problems = {}
    try:
        sampler.sample()
        stop.wait(1)
        while not stop.is_set():
            readings = sampler.sample()
            current = {r.id: f"{r.name}: {r.note}" for r in readings if r.watts is None and r.note}
            for id, text in current.items():
                if problems.get(id) != text:
                    log.warning("%s (the total stays unknown until this is fixed)", text)
            problems = current
            publisher.publish(summarize(readings, cfg))
            stop.wait(cfg.server.interval)
    finally:
        publisher.stop()


def main():
    parser = argparse.ArgumentParser(prog="wattdunit")
    parser.add_argument("command", choices=["run", "detect", "drives", "forget"], nargs="?", default="run",
                        help="run: publish to Home Assistant; detect: print what is found and exit; "
                             "drives: only watch which hard drives are spun down; "
                             "forget: remove this server from Home Assistant")
    parser.add_argument("-c", "--config", default=os.environ.get("WATTDUNIT_CONFIG", "config.toml"))
    parser.add_argument("-s", "--seconds", type=float, default=3, help="how long detect measures")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.command == "drives":
            DriveWatcher(DRIVES_FILE, sys_root=SYS, dev_root=DEV).loop(stop_on_signal())
            return
        cfg = load(args.config)
        if args.command == "detect":
            detect(cfg, args.seconds)
        elif args.command == "forget":
            from .mqtt import ForgetError, forget
            try:
                count = forget(cfg)
            except ForgetError as e:
                sys.exit(f"could not remove it from Home Assistant: {e}")
            print(f"Removed {cfg.server.name} from Home Assistant ({count} retained messages)."
                  if count else f"Home Assistant had nothing from {cfg.server.name}.")
        else:
            run(cfg)
    except ConfigError as e:
        sys.exit(f"config error: {e}")


if __name__ == "__main__":
    main()
