"""Configuration: one YAML file (see config.example.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .snapshots import SnapshotConfig

import yaml


class ConfigError(ValueError):
    pass


@dataclass
class Mqtt:
    host: str = "127.0.0.1"
    port: int = 1883
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    client_id: str = "homekit-mqtt"
    tls: bool = False
    prefix: str = "pikit/"


@dataclass
class Config:
    identity: str = "/etc/homekit-mqtt/identity.json"
    state: str = "/var/lib/homekit-mqtt"
    mqtt: Mqtt = field(default_factory=Mqtt)
    poll: float = 300.0             # seconds between reads of what doesn't send events
    refresh: float = 3600.0         # seconds between reads of everything (0 = never)
    poll_all_models: list[str] = field(default_factory=lambda: ["HomePod"])
    default_room: str = "Home"
    read_only: bool = False
    only: list[str] = field(default_factory=list)
    skip: list[str] = field(default_factory=list)
    scenes: dict[str, dict[str, object]] = field(default_factory=dict)
    snapshots: SnapshotConfig = field(default_factory=SnapshotConfig)
    homebridge: list[str] = field(default_factory=list)   # where to take Homebridge's bridge keys from: persist folders, or the key helper's socket
    log_level: str = "INFO"

    @property
    def snapshot_dir(self) -> str:
        return self.snapshots.dir or os.path.join(self.state, "snapshots")

    @property
    def layout_path(self) -> str:
        return os.path.join(self.state, "layout.json")

    def wanted(self, accessory_id: str, name: str = "") -> bool:
        """Whether to connect to this accessory (a bridge counts as one): `only` and `skip` list
        accessory ids or advertised names."""
        keys = {accessory_id.lower(), name.lower()}
        if self.only and not keys & {str(x).lower() for x in self.only}:
            return False
        return not keys & {str(x).lower() for x in self.skip}


def _number(raw: dict, key: str, default: float, minimum: float) -> float:
    v = raw.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (v != 0 and v < minimum):
        raise ConfigError(f"{key}: expected a number of seconds (at least {minimum:g}, or 0 for off)")
    return float(v)


def _folders(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise ConfigError("homebridge: expected a folder or a socket (or a list of them)")
    return [x.strip() for x in v]


def parse(raw: dict | None) -> Config:
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ConfigError("the config isn't a mapping")
    known = {"identity", "state", "mqtt", "poll", "refresh", "poll_all_models", "default_room", "read_only",
             "only", "skip", "scenes", "snapshots", "homebridge", "log_level"}
    extra = set(raw) - known
    if extra:
        raise ConfigError(f"unknown setting(s): {', '.join(sorted(extra))}")
    m = raw.get("mqtt") or {}
    if not isinstance(m, dict):
        raise ConfigError("mqtt: expected a mapping")
    extra = set(m) - {"host", "port", "username", "password", "client_id", "tls", "prefix"}
    if extra:
        raise ConfigError(f"mqtt: unknown setting(s): {', '.join(sorted(extra))}")
    prefix = str(m.get("prefix", "pikit")).strip("/")
    if not prefix or any(ch in prefix for ch in "+#$"):
        raise ConfigError("mqtt.prefix: expected a plain topic root, e.g. pikit")
    mqtt = Mqtt(host=str(m.get("host", "127.0.0.1")), port=int(m.get("port", 1883)),
                username=None if m.get("username") is None else str(m["username"]),
                password=None if m.get("password") is None else str(m["password"]),
                client_id=str(m.get("client_id", "homekit-mqtt")), tls=bool(m.get("tls", False)),
                prefix=prefix + "/")
    scenes = raw.get("scenes") or {}
    if not isinstance(scenes, dict) or any(not isinstance(v, dict) or not v for v in scenes.values()):
        raise ConfigError("scenes: expected  <name>: { '<Room>/<Accessory>/<Characteristic>': value, … }")
    sn = raw.get("snapshots") or {}
    if isinstance(sn, bool):
        sn = {"enabled": sn}
    if not isinstance(sn, dict) or set(sn) - set(SnapshotConfig.__dataclass_fields__):
        raise ConfigError(f"snapshots: expected a mapping of {', '.join(SnapshotConfig.__dataclass_fields__)}")
    try:
        d = SnapshotConfig()
        snapshots = SnapshotConfig(**{k: type(getattr(d, k))(v) for k, v in sn.items()})
    except (TypeError, ValueError):
        raise ConfigError("snapshots: a setting has the wrong kind of value") from None
    if "enabled" not in sn and sn:
        snapshots.enabled = True
    if snapshots.per_day < 1 or snapshots.days < 1 or snapshots.max_mb < 1:
        raise ConfigError("snapshots: per_day, days and max_mb must be at least 1")
    if any(not str(u).startswith("rtsp://") for u in snapshots.live.values()):
        raise ConfigError("snapshots.live: expected  <Room>/<Accessory>: rtsp://…")
    cfg = Config(
        identity=str(raw.get("identity", Config.identity)), state=str(raw.get("state", Config.state)), mqtt=mqtt,
        poll=_number(raw, "poll", 300, 5), refresh=_number(raw, "refresh", 3600, 60),
        poll_all_models=[str(x) for x in raw.get("poll_all_models", ["HomePod"]) or []],
        default_room=str(raw.get("default_room", "Home")), read_only=bool(raw.get("read_only", False)),
        only=[str(x) for x in raw.get("only") or []], skip=[str(x) for x in raw.get("skip") or []],
        scenes={str(k): {str(t): v for t, v in acts.items()} for k, acts in scenes.items()},
        snapshots=snapshots, homebridge=_folders(raw.get("homebridge")), log_level=str(raw.get("log_level", "INFO")).upper())
    if cfg.poll == 0:
        raise ConfigError("poll: can't be 0 (some accessories only answer when asked)")
    return cfg


def load(path: str) -> Config:
    try:
        with open(path) as f:
            raw = yaml.safe_load(f)
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror}") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: not valid YAML ({e})") from None
    return parse(raw)
