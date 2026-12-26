"""The public half of Homebridge's pairing files, for a service that may not read them.

Homebridge (hap-nodejs 2.4 and later) saves persist/AccessoryInfo.<id>.json readable by its own user only:
the files hold each bridge's private key and setup code. This little program runs as that user, started by
systemd for each connection to a local socket only homekit-mqtt may open (systemd/homekit-mqtt-keys.socket).
It takes no input and prints one JSON object with the public part of every file:

    {"bridges": {"0EB265CBFE52": {"signPk": "<hex>", "pairedClients": {"<controller id>": "<public key hex>"}}},
     "problems": ["AccessoryInfo.….json: permission denied"]}

    python hbkeys.py /var/lib/homebridge/persist

Standard library only, and it stands alone (it isn't run as part of the package)."""

from __future__ import annotations

import json
import os
import re
import sys

MAX_BYTES = 1 << 20
FILE = re.compile(r"AccessoryInfo\.([0-9A-Fa-f]{12})\.json$")
HEX_KEY = re.compile(r"[0-9A-Fa-f]{64}$")


def why(e: Exception) -> str:
    if isinstance(e, PermissionError):
        return "permission denied"
    return (e.strerror or type(e).__name__).lower() if isinstance(e, OSError) else "not understood"


def _public(data) -> dict | None:
    """Just the public fields, and only when they look like public keys (64 hex; a private key has 128)."""
    if not isinstance(data, dict):
        return None
    pub, clients = data.get("signPk"), data.get("pairedClients") or {}
    if not isinstance(pub, str) or not HEX_KEY.match(pub.strip()) or not isinstance(clients, dict):
        return None
    return {"signPk": pub.strip().lower(),
            "pairedClients": {k: v.strip().lower() for k, v in clients.items()
                              if isinstance(v, str) and HEX_KEY.match(v.strip())}}


def read(folder: str) -> dict:
    """{"bridges": {id: public fields}, "problems": [text]} for one persist folder. Never raises, and a
    problem never quotes a file's content."""
    bridges, problems = {}, []
    try:
        names = sorted(os.listdir(folder))
    except OSError as e:
        return {"bridges": {}, "problems": [f"{folder}: {why(e)}"]}
    for name in names:
        m = FILE.match(name)
        if not m:
            continue
        try:
            with open(os.path.join(folder, name), "rb") as f:
                raw = f.read(MAX_BYTES + 1)
            info = _public(json.loads(raw)) if len(raw) <= MAX_BYTES else None
        except (OSError, ValueError) as e:
            problems.append(f"{name}: {why(e)}")
            continue
        if info is None:
            problems.append(f"{name}: not understood")
        else:
            bridges[m.group(1).upper()] = info
    return {"bridges": bridges, "problems": problems}


if __name__ == "__main__":
    json.dump(read(sys.argv[1]), sys.stdout)
