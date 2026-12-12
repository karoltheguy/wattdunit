"""Loads config.toml. Unknown keys are rejected so typos don't pass silently."""

import socket
import tomllib
from dataclasses import dataclass, field, fields


class ConfigError(Exception):
    pass


@dataclass
class Mqtt:
    host: str = ""
    port: int = 1883
    username: str = ""
    password: str = ""
    tls: bool = False
    ca_file: str = ""
    discovery_prefix: str = "homeassistant"


@dataclass
class Server:
    name: str = field(default_factory=socket.gethostname)
    interval: float = 10
    base_watts: float = 0
    psu_efficiency: float = 1.0


@dataclass
class Cpu:
    idle_watts: float = 0
    max_watts: float = 0


@dataclass
class Gpu:
    exclude: list[str] = field(default_factory=list)
    include_integrated: bool = False


@dataclass
class Drive:
    match: str = ""
    exclude: bool = False
    standby_watts: float | None = None
    idle_watts: float | None = None
    active_watts: float | None = None


@dataclass
class Config:
    mqtt: Mqtt = field(default_factory=Mqtt)
    server: Server = field(default_factory=Server)
    cpu: Cpu = field(default_factory=Cpu)
    gpu: Gpu = field(default_factory=Gpu)
    drive: list[Drive] = field(default_factory=list)


def _build(cls, data, where):
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a table")
    known = {f.name: f for f in fields(cls)}
    for key, value in data.items():
        if key not in known:
            raise ConfigError(f"unknown setting '{key}' in {where} (known: {', '.join(known)})")
        expected = known[key].type
        if expected in (float, float | None):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif expected is int:
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif expected == list[str]:
            ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
        else:
            ok = isinstance(value, expected)
        if not ok:
            # Leave the value out: it may be a password that was not quoted.
            raise ConfigError(f"{where} {key} has the wrong type: {type(value).__name__}")
        if key.endswith("_watts") and value < 0:
            raise ConfigError(f"{where} {key} must not be negative")
    return cls(**data)


def parse(data: dict) -> Config:
    sections = {"mqtt": Mqtt, "server": Server, "cpu": Cpu, "gpu": Gpu}
    unknown = set(data) - set(sections) - {"drive"}
    if unknown:
        raise ConfigError(f"unknown section: {', '.join(sorted(unknown))}")
    drives = data.get("drive", [])
    if not isinstance(drives, list):
        raise ConfigError("write drive entries as [[drive]], with double brackets")

    cfg = Config(
        **{name: _build(cls, data.get(name, {}), f"[{name}]") for name, cls in sections.items()},
        drive=[_build(Drive, d, "[[drive]]") for d in drives],
    )
    if any(not d.match for d in cfg.drive):
        raise ConfigError("every [[drive]] needs a 'match'")
    if not 1 <= cfg.server.interval <= 60:
        # RAPL counters can wrap in a few minutes at high load; stay well below that.
        raise ConfigError("[server] interval must be between 1 and 60 seconds")
    if not 0 < cfg.server.psu_efficiency <= 1:
        raise ConfigError("[server] psu_efficiency must be above 0 and at most 1, e.g. 0.9")
    if cfg.cpu.max_watts and cfg.cpu.max_watts < cfg.cpu.idle_watts:
        raise ConfigError("[cpu] max_watts must not be below idle_watts")
    return cfg


def load(path) -> Config:
    try:
        with open(path, "rb") as f:
            return parse(tomllib.load(f))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    except PermissionError as e:
        raise ConfigError(f"cannot read {path}: permission denied. "
                          "Run with sudo; for the container, also run: sudo chown root config.toml") from e
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from e
