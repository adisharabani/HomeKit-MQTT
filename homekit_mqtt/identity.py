"""The controller identity: the key pair(s) the accessories already trust, and each accessory's
public key. Read from a file exported once from Apple's keychain (see the README). No network here.

A controller identity is an Ed25519 key pair plus the controller's pairing id; it is already on the
pairing list of every accessory in the home, so no setup codes are needed. Each accessory's long-term
public key is what Pair-Verify checks, so we only ever talk to the genuine accessory.

Accepted files:
  * JSON  {"controllers": [{"iOSPairingId", "iOSDeviceLTSK", "iOSDeviceLTPK"?}, …],
           "accessories": {"<accessory id>": "<public key hex>", …}}      (accessories may also be a
           list of {"AccessoryPairingID", "AccessoryLTPK"})
  * JSON  aiohomekit pairing data, keyed by accessory id (each record holds both sides)
  * text  the macOS keychain export of github.com/barneyonline/ha-homepod-sensor-link:
              HomeKit Pairing Identity (com.apple.hap.pairing)
              Account: <controller id>
              Key: <128 hex>
              Paired HomeKit Accessory (com.apple.hap.pairing)
              Account: <accessory id>
              Key: <64 hex>
  * CSV   with the columns Account, Password, App / Group (iOS keychain viewers)

The private key never appears in an error, a log line or repr().
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import socket
import stat
import time
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import hbkeys

MAX_BYTES = 1024 * 1024
GROUP = "com.apple.hap.pairing"


class IdentityError(ValueError):
    """The identity file can't be used. The message never contains key material."""


def public_of(private_hex: str) -> str:
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_hex)).public_key().public_bytes_raw().hex()


def _hex(value, chars: int, what: str) -> str:
    if not isinstance(value, str):
        raise IdentityError(f"{what}: not a hex string")
    v = value.strip().lower()
    if len(v) != chars or not re.fullmatch(r"[0-9a-f]*", v):
        raise IdentityError(f"{what}: expected {chars} hex characters")
    return v


def _id(value, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or any(ord(c) < 32 for c in value):
        raise IdentityError(f"{what}: not a usable id")
    return value.strip()


@dataclass(frozen=True)
class Controller:
    pairing_id: str
    public: str
    private: str = field(repr=False)

    def __repr__(self) -> str:   # never the private key
        return f"Controller({self.pairing_id}, public {self.public[:8]}…)"


@dataclass
class Identity:
    controllers: list[Controller]
    accessories: dict[str, str]          # accessory id (lower case) → public key hex
    raw_ids: dict[str, str] = field(default_factory=dict)   # lower case → as written (Pair-Verify compares exactly)

    def raw_id(self, accessory_id: str) -> str:
        return self.raw_ids.get(accessory_id.lower(), accessory_id)

    def summary(self) -> str:
        return (f"{len(self.controllers)} controller identit{'y' if len(self.controllers) == 1 else 'ies'}, "
                f"{len(self.accessories)} accessory key{'' if len(self.accessories) == 1 else 's'}")

    def to_json(self) -> str:
        return json.dumps({
            "controllers": [{"iOSPairingId": c.pairing_id, "iOSDeviceLTPK": c.public, "iOSDeviceLTSK": c.private}
                            for c in self.controllers],
            "accessories": {self.raw_id(k): v for k, v in sorted(self.accessories.items())},
        }, indent=2) + "\n"


def _controller(pairing_id, private=None, public=None, both=None) -> Controller:
    """From the two halves, or from Apple's 64-byte record (the halves in either order)."""
    pid = _id(pairing_id, "controller id")
    what = f"controller {pid}"
    if both is not None:
        b = _hex(both, 128, what)
        for priv, pub in ((b[64:], b[:64]), (b[:64], b[64:])):
            if public_of(priv) == pub:
                return Controller(pid, pub, priv)
        raise IdentityError(f"{what}: the two halves of the key don't belong together")
    priv = _hex(private, 64, what + " private key")
    derived = public_of(priv)
    if public is not None and _hex(public, 64, what + " public key") != derived:
        raise IdentityError(f"{what}: the public key doesn't belong to the private key")
    return Controller(pid, derived, priv)


def _build(controllers: list[Controller], accessories: list[tuple[str, str]]) -> Identity:
    seen: dict[str, Controller] = {}
    for c in controllers:
        if c.pairing_id in seen and seen[c.pairing_id] != c:
            raise IdentityError(f"controller {c.pairing_id}: two different keys in the file")
        seen[c.pairing_id] = c
    if not seen:
        raise IdentityError("no controller identity in the file")
    pins: dict[str, str] = {}
    raws: dict[str, str] = {}
    for raw_id, key in accessories:
        aid = _id(raw_id, "accessory id").lower()
        raws[aid] = _id(raw_id, "accessory id")
        pub = _hex(key, 64, f"accessory {aid} key")
        if pins.get(aid, pub) != pub:
            raise IdentityError(f"accessory {aid}: two different keys in the file")
        pins[aid] = pub
    return Identity(list(seen.values()), pins, raws)


def _from_json(data) -> Identity:
    if not isinstance(data, dict):
        raise IdentityError("the JSON isn't an object")
    controllers: list[Controller] = []
    accessories: list[tuple[str, str]] = []
    if "controllers" in data:
        for c in data.get("controllers") or []:
            controllers.append(_controller(c.get("iOSPairingId"), c.get("iOSDeviceLTSK"), c.get("iOSDeviceLTPK")))
        acc = data.get("accessories") or {}
        if isinstance(acc, dict):
            accessories = list(acc.items())
        else:
            accessories = [(a.get("AccessoryPairingID"), a.get("AccessoryLTPK")) for a in acc]
    elif "iOSDeviceLTSK" in data:      # one aiohomekit pairing record
        data = {data.get("AccessoryPairingID", ""): data}
    if not controllers:
        for key, rec in data.items():   # aiohomekit pairing data, keyed by accessory id
            if not isinstance(rec, dict) or "iOSDeviceLTSK" not in rec:
                raise IdentityError("not a controller identity file (see the README for the formats)")
            controllers.append(_controller(rec.get("iOSPairingId"), rec.get("iOSDeviceLTSK"), rec.get("iOSDeviceLTPK")))
            if rec.get("AccessoryPairingID"):
                accessories.append((rec["AccessoryPairingID"], rec.get("AccessoryLTPK")))
    return _build(controllers, accessories)


_BLOCK = re.compile(r"^\s*(?P<label>[^\n]*?)\s*(?:\(" + re.escape(GROUP) + r"\))?\s*\n\s*Account:[ \t]*(?P<account>[^\n]*)\n\s*Key:[ \t]*(?P<key>[0-9a-fA-F]+)\s*$",
                    re.MULTILINE)


def _from_text(text: str) -> Identity:
    controllers: list[Controller] = []
    accessories: list[tuple[str, str]] = []
    for m in _BLOCK.finditer(text):
        account, key = m.group("account").strip(), m.group("key")
        if len(key) == 128:
            controllers.append(_controller(account, both=key))
        elif len(key) == 64:
            accessories.append((account, key))
        else:
            raise IdentityError(f"record '{m.group('label')[:40]}': a key of unexpected length")
    return _build(controllers, accessories)


def _from_csv(text: str) -> Identity:
    reader = csv.DictReader(io.StringIO(text))
    if not {"Account", "Password"} <= set(reader.fieldnames or []):
        raise IdentityError("not a controller identity file (see the README for the formats)")
    controllers: list[Controller] = []
    accessories: list[tuple[str, str]] = []
    for row in reader:
        if row.get("App / Group") not in (None, "", GROUP):
            continue
        account, value = (row.get("Account") or "").strip(), (row.get("Password") or "").strip()
        if not account or not re.fullmatch(r"[0-9a-fA-F]+", value):
            continue                    # label-only records (Bluetooth identifiers …)
        if len(value) == 128:
            controllers.append(_controller(account, both=value))
        elif len(value) == 64:
            accessories.append((account, value))
    return _build(controllers, accessories)


def parse(content: str | bytes) -> Identity:
    if len(content) > MAX_BYTES:
        raise IdentityError("the identity file is too large")
    text = content.decode("utf-8-sig") if isinstance(content, bytes) else content.removeprefix("﻿")
    try:
        if text.lstrip().startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                raise IdentityError("the identity file isn't valid JSON") from None
            return _from_json(data)
        if "Account:" in text and "Key:" in text:
            return _from_text(text)
        return _from_csv(text)
    except IdentityError:
        raise
    except Exception:
        # nothing of the file's content in the error
        raise IdentityError("the identity file couldn't be understood") from None


def load(path: str, *, strict_permissions: bool = True) -> Identity:
    """Read the identity file. It must not be readable by other users (it's the home's master key)."""
    try:
        st = os.stat(path)
    except OSError as e:
        raise IdentityError(f"{path}: {e.strerror}") from None
    if not stat.S_ISREG(st.st_mode):
        raise IdentityError(f"{path}: not a file")
    if strict_permissions and st.st_mode & 0o007:
        raise IdentityError(f"{path}: readable by everyone on this machine; chmod 600 (or 640) it first")
    with open(path, "rb") as f:
        return parse(f.read(MAX_BYTES + 1))


def save(identity: Identity, path: str) -> None:
    """Write an identity file, private from the first byte (0600)."""
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(identity.to_json())
    os.replace(tmp, path)


HELPER_TIMEOUT = 5.0   # seconds for the key helper to answer


def _ask_helper(path: str) -> dict:
    """What the key helper (hbkeys.py, behind a local socket) prints: the public part of the pairing files."""
    chunks, size, end = [], 0, time.monotonic() + HELPER_TIMEOUT
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(HELPER_TIMEOUT)
        s.connect(path)
        while chunk := s.recv(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_BYTES or time.monotonic() > end:
                raise ValueError("answer too long")
    data = json.loads(b"".join(chunks))
    if not isinstance(data, dict) or not isinstance(data.get("bridges"), dict):
        raise ValueError("answer not understood")
    return data


def _is_socket(path: str) -> bool:
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return path.endswith(".sock")   # not there (yet): say so as a helper that doesn't answer


def homebridge_keys(identity: Identity, sources: list[str], problems: list[str] | None = None) -> dict[str, tuple[str, str]]:
    """Accessory keys from Homebridge's own pairing files (persist/AccessoryInfo.<id>.json), for the
    bridges and child bridges that have one of our controllers on their pairing list with our very
    public key: accessory id (lower case) → (id as advertised, accessory public key). A source is the
    persist folder, or the socket of the helper that reads it for us. Unreadable or odd files are skipped,
    and noted in `problems`. The accessory's private key in those files is never kept."""
    ours = {c.pairing_id: c.public for c in identity.controllers}
    found: dict[str, tuple[str, str]] = {}
    for src in sources:
        if _is_socket(src):
            try:
                got = _ask_helper(src)
            except (OSError, ValueError) as e:
                got = {"bridges": {}, "problems": [f"key helper {src}: {str(e) or type(e).__name__}"]}
        else:
            got = hbkeys.read(src)
        if problems is not None:
            problems += [str(p) for p in got.get("problems") or []]
        for ident, info in got["bridges"].items():
            try:
                if not any(ours.get(k) == v for k, v in info["pairedClients"].items()):
                    continue
                pub = _hex(info["signPk"], 64, "accessory key")
            except (KeyError, TypeError, AttributeError, IdentityError):
                continue
            raw = ":".join(ident[i:i + 2] for i in range(0, 12, 2))
            found[raw.lower()] = (raw, pub)
    return found


def add_homebridge(identity: Identity, sources: list[str], problems: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Add the Homebridge bridges we're paired with that the identity file doesn't name yet.
    Returns (ids added, ids whose Homebridge key differs from the identity file's – the file wins);
    `problems` collects what couldn't be read."""
    added, differ = [], []
    for aid, (raw, pub) in homebridge_keys(identity, sources, problems).items():
        have = identity.accessories.get(aid)
        if have is None:
            identity.accessories[aid] = pub
            identity.raw_ids[aid] = raw
            added.append(raw)
        elif have != pub:
            differ.append(raw)
    return added, differ


def problems_text(problems: list[str]) -> str:
    """A few of them in one line for the log."""
    more = len(problems) - 3
    return "; ".join(problems[:3]) + (f"; and {more} more" if more > 0 else "")


def new_controller(pairing_id: str) -> Controller:
    key = Ed25519PrivateKey.generate()
    return Controller(pairing_id, key.public_key().public_bytes_raw().hex(), key.private_bytes_raw().hex())
