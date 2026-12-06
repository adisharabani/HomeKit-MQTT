"""From what the accessories say about themselves (HAP) to the feed's layout: rooms, names, ids, topics.

HAP knows an accessory's services and characteristics, but not which room it is in, what it was
renamed to in the Home app, or the ids a HomeKit app sees. Those live in the *layout* — a JSON file
this service keeps (layout.json), keyed by where the thing is on the wire:

    {"rooms":       {"Kitchen": "<room id>"},
     "accessories": {"<pairing id>/<aid>": {"id": …, "name": "Kitchen Light", "room": "Kitchen",
                         "services":        {"<iid>": {"id": …, "name": …}},
                         "characteristics": {"<iid>": {"id": …, "topic": "Power State", "name": …}}}},
     "scenes":      {"Good Night": "<scene id>"}}

`adopt()` fills it from another feed's $structure (HomePad's), matching accessories by serial number
and name, so rooms, names, ids and topics carry over unchanged. Anything not in the layout gets a
default (the accessory's own name, the default room, ids derived from its place on the wire) and is
added to the file, where its name and room can be edited by hand.

Pure functions; no network.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field

from . import names

NS = uuid.UUID("6f4b6f0e-6d1c-5d0a-9f3e-2a1c0e5b7a11")     # for ids of things no layout names
SKIP_FORMATS = {"tlv8", "data"}
_BAD = re.compile(r"[/+#\x00-\x1f]")


def segment(name: str) -> str:
    """A name as one MQTT topic level."""
    s = _BAD.sub("-", str(name or "")).strip()
    return s or "-"


def make_id(*parts) -> str:
    return str(uuid.uuid5(NS, "/".join(str(p) for p in parts))).upper()


@dataclass
class Char:
    pairing: str
    aid: int
    iid: int
    short: str                 # HAP type, short
    type: str                  # its name ("Power State")
    id: str = ""
    name: str = ""
    seg: str = ""              # last topic level
    topic: str = ""            # Room/Accessory/seg (no prefix)
    format: str | None = None
    units: str | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    readable: bool = True
    writable: bool = False
    events: bool = False
    value: object = None       # the value in the accessory's own listing, if any

    @property
    def key(self) -> tuple[int, int]:
        return (self.aid, self.iid)

    @property
    def button(self) -> bool:
        return self.short == names.PROGRAMMABLE_SWITCH_EVENT


@dataclass
class Service:
    iid: int
    short: str
    type: str
    id: str = ""
    name: str = ""
    chars: list[Char] = field(default_factory=list)


@dataclass
class Accessory:
    pairing: str
    aid: int
    name: str = ""             # the device's own name
    manufacturer: str = ""
    model: str = ""
    serial: str = ""
    id: str = ""
    room: str = ""
    room_id: str = ""
    feed_name: str = ""        # the name in the feed (the layout's, else the device's own)
    host: str = ""             # the name the device itself goes by on the network (a HomePod's AirPlay name)
    services: list[Service] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.pairing}/{self.aid}"

    @property
    def path(self) -> str:
        return f"{segment(self.room)}/{segment(self.feed_name)}"

    @property
    def chars(self) -> list[Char]:
        return [c for s in self.services for c in s.chars]


# ---------------------------------------------------------------------------- from HAP
def parse_accessories(pairing_id: str, listing: list[dict]) -> list[Accessory]:
    """The accessory's own listing (GET /accessories) → Accessory objects, with only what the feed
    publishes: no Accessory Information / protocol services, no binary (tlv8, data) characteristics.
    An accessory left with nothing (a bridge itself) is dropped."""
    out: list[Accessory] = []
    pid = pairing_id.lower()
    for a in listing or []:
        acc = Accessory(pid, int(a["aid"]))
        for s in a.get("services") or []:
            sshort = names.short(s.get("type", ""))
            chars = s.get("characteristics") or []
            if sshort == names.ACCESSORY_INFORMATION:
                for c in chars:
                    cs, v = names.short(c.get("type", "")), c.get("value")
                    if v is None:
                        continue
                    if cs == names.NAME:
                        acc.name = str(v)
                    elif cs == names.MANUFACTURER:
                        acc.manufacturer = str(v)
                    elif cs == names.MODEL:
                        acc.model = str(v)
                    elif cs == names.SERIAL_NUMBER:
                        acc.serial = str(v)
                continue
            if sshort in names.HIDDEN_SERVICES:
                continue
            svc = Service(int(s["iid"]), sshort, names.service_name(s.get("type", "")))
            for c in chars:
                cs = names.short(c.get("type", ""))
                perms = c.get("perms") or []
                fmt = c.get("format")
                if cs == names.NAME:
                    if c.get("value") is not None:
                        svc.name = str(c["value"])
                    continue
                if fmt in SKIP_FORMATS or not ({"pr", "pw", "ev"} & set(perms)):
                    continue
                svc.chars.append(Char(
                    pid, acc.aid, int(c["iid"]), cs, names.characteristic_name(c.get("type", ""), c.get("description")),
                    format=fmt, units=c.get("unit"), min=c.get("minValue"), max=c.get("maxValue"), step=c.get("minStep"),
                    readable="pr" in perms, writable="pw" in perms, events="ev" in perms, value=c.get("value")))
            if svc.chars:
                acc.services.append(svc)
        if acc.services:
            out.append(acc)
    return out


def without_values(listing: list[dict]) -> list[dict]:
    """A listing to keep on disk: what the accessories are, not what their values were (names, makers
    and serial numbers stay: they are what the accessory is)."""
    out = []
    for a in listing or []:
        services = []
        for s in a.get("services") or []:
            keep_all = names.short(s.get("type", "")) == names.ACCESSORY_INFORMATION
            chars = [c if keep_all or names.short(c.get("type", "")) == names.NAME
                     else {k: v for k, v in c.items() if k != "value"} for c in s.get("characteristics") or []]
            services.append({**s, "characteristics": chars})
        out.append({**a, "services": services})
    return out


# ---------------------------------------------------------------------------- the layout
def empty_layout() -> dict:
    return {"rooms": {}, "accessories": {}, "scenes": {}}


def place(host: str, model: str, rooms: list[str]) -> tuple[str, str | None]:
    """Name and room for a device from the name it announces on the network. A HomePod is named in the
    Home app, usually after its room: "Kitchen HomePod" → room Kitchen; "Study" → "Study HomePod" in Study.
    No room of that name → (host, None)."""
    h = host.strip()
    fits = [r for r in rooms if h.lower() == r.lower() or h.lower().startswith(r.lower() + " ")]
    if not fits:
        return h, None
    room = max(fits, key=len)
    return (f"{h} {model}".strip() if h.lower() == room.lower() else h), room


def apply_layout(accessories: list[Accessory], layout: dict, default_room: str = "Home") -> bool:
    """Give every accessory, service and characteristic its id, name and topic: from the layout where
    it has them, defaults otherwise (and those are added to the layout). True if the layout grew."""
    grew = False
    rooms = layout.setdefault("rooms", {})
    entries = layout.setdefault("accessories", {})
    used_paths: dict[str, str] = {}
    for acc in sorted(accessories, key=lambda a: (a.key not in entries, a.pairing, a.aid)):
        e = entries.get(acc.key)
        if e is None:
            e = entries[acc.key] = {"id": make_id(acc.pairing, acc.aid), "name": acc.name or f"Accessory {acc.aid}",
                                    "room": default_room}
            grew = True
        acc.id = e.setdefault("id", make_id(acc.pairing, acc.aid))
        if acc.host:
            # still where we put it ourselves (the defaults, or an earlier placing)? then follow the
            # device's own name; a name or room edited in layout.json, or adopted, is left alone
            was = e.get("placed") or {"name": acc.name or f"Accessory {acc.aid}", "room": default_room}
            name, room = place(acc.host, acc.model, [r for r in rooms if r != default_room])
            now = {"name": name, "room": room or default_room}
            if {"name": e.get("name"), "room": e.get("room")} == was and e.get("placed") != now:
                e.update(now, placed=now)
                grew = True
        acc.feed_name = e.get("name") or acc.name or f"Accessory {acc.aid}"
        acc.room = e.get("room") or default_room
        if acc.room not in rooms:
            rooms[acc.room] = make_id("room", acc.room)
            grew = True
        acc.room_id = rooms[acc.room]
        base, n = acc.feed_name, 2
        while used_paths.get(acc.path, acc.key) != acc.key:      # two accessories, one name, one room
            acc.feed_name = f"{base} {n}"
            n += 1
        used_paths[acc.path] = acc.key

        se, ce = e.setdefault("services", {}), e.setdefault("characteristics", {})
        type_count: dict[str, int] = {}
        for c in acc.chars:
            type_count[c.type] = type_count.get(c.type, 0) + 1
        taken = {v.get("topic") for k, v in ce.items() if v.get("topic")}
        for svc in acc.services:
            s = se.get(str(svc.iid))
            if s is None:
                s = se[str(svc.iid)] = {"id": make_id(acc.pairing, acc.aid, svc.iid)}
                grew = True
            svc.id = s["id"]
            svc.name = s.get("name") or svc.name or acc.feed_name
            svc.type = s.get("type") or svc.type
            svc.chars = [c for c in svc.chars if not (ce.get(str(c.iid)) or {}).get("skip")]
            for c in svc.chars:
                c.type = (ce.get(str(c.iid)) or {}).get("type") or c.type
                x = ce.get(str(c.iid))
                if x is None or "id" not in x:
                    seg = c.type if type_count[c.type] == 1 else f"{svc.name if svc.name != acc.feed_name else svc.type} {c.type}"
                    seg = segment(seg)
                    if seg in taken:
                        seg = f"{seg} {c.iid}"
                    taken.add(seg)
                    x = ce[str(c.iid)] = {"id": make_id(acc.pairing, acc.aid, c.iid), "topic": seg}
                    grew = True
                c.id = x["id"]
                c.seg = segment(x.get("topic") or c.type)
                c.name = x.get("name") or acc.feed_name
                c.topic = f"{acc.path}/{c.seg}"
        acc.services = [s for s in acc.services if s.chars]
    return grew


def structure(accessories: list[Accessory], scenes: dict[str, str], prefix: str) -> dict:
    """The feed's $structure message. `scenes`: name → id."""
    rooms: dict[str, str] = {}
    out = {"rooms": [], "accessories": [], "services": [], "characteristics": [], "scenes": []}
    for acc in sorted(accessories, key=lambda a: a.path):
        rooms[acc.room_id] = acc.room
        out["accessories"].append({"id": acc.id, "room_id": acc.room_id, "name": acc.feed_name,
                                   "manufacturer": acc.manufacturer, "model": acc.model, "serial_number": acc.serial})
        for svc in acc.services:
            out["services"].append({"id": svc.id, "accessory_id": acc.id, "type": svc.type, "name": svc.name})
            for c in svc.chars:
                item = {"id": c.id, "name": c.name, "service_id": svc.id, "topic": prefix + c.topic, "type": c.type,
                        "format": c.format, "writable": c.writable}
                for k, v in (("units", c.units), ("min", c.min), ("max", c.max), ("step", c.step)):
                    if v is not None:
                        item[k] = v
                out["characteristics"].append(item)
    out["rooms"] = [{"id": i, "name": n} for i, n in sorted(rooms.items(), key=lambda kv: kv[1])]
    out["scenes"] = [{"id": i, "name": n} for n, i in sorted(scenes.items())]
    return out


# ---------------------------------------------------------------------------- adopting another feed's layout
def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def _pair(left: list, right: list, lkey, rkey) -> list[tuple]:
    """Pair items whose keys are equal; several with one key pair up in order."""
    pairs, pool = [], {}
    for r in right:
        pool.setdefault(rkey(r), []).append(r)
    for item in left:
        cands = pool.get(lkey(item))
        if cands:
            pairs.append((item, cands.pop(0)))
    return pairs


def adopt(accessories: list[Accessory], other: dict, layout: dict | None = None,
          extras: bool = True) -> tuple[dict, dict]:
    """Match our accessories against another feed's $structure (HomePad's homekit/$structure) and
    return (layout, report): the layout carries over the other feed's rooms, names, ids and topics.

    An accessory is matched by its serial number (with manufacturer and model, when several share
    one), else by its name. Within it, services by type (then name, then order) and characteristics
    by type. What an existing layout already holds is kept for everything that isn't matched.

    extras=False: within a matched accessory, values the other feed doesn't have are marked
    {"skip": true} in the layout and not published, so the two feeds hold the same things (remove
    the mark in layout.json to publish one). Accessories the other feed lacks are always kept."""
    layout = layout or empty_layout()
    rooms = {r["id"]: r["name"] for r in other.get("rooms") or []}
    o_accs = list(other.get("accessories") or [])
    o_svcs: dict[str, list[dict]] = {}
    for s in other.get("services") or []:
        o_svcs.setdefault(s.get("accessory_id"), []).append(s)
    o_chars: dict[str, list[dict]] = {}
    for c in other.get("characteristics") or []:
        o_chars.setdefault(c.get("service_id"), []).append(c)

    matched: dict[str, dict] = {}       # our accessory key → theirs
    taken: set[str] = set()

    def run(key_ours, key_theirs):
        """Match where a key is unique on both sides among what's still unmatched."""
        ours: dict[tuple, list[Accessory]] = {}
        theirs: dict[tuple, list[dict]] = {}
        for a in accessories:
            k = key_ours(a)
            if a.key not in matched and k:
                ours.setdefault(k, []).append(a)
        for o in o_accs:
            k = key_theirs(o)
            if o["id"] not in taken and k:
                theirs.setdefault(k, []).append(o)
        for k, mine in ours.items():
            if len(mine) == 1 and len(theirs.get(k, [])) == 1:
                matched[mine[0].key] = theirs[k][0]
                taken.add(theirs[k][0]["id"])

    def full(n):
        return all(n) and n

    run(lambda a: full((_norm(a.serial), _norm(a.model), _norm(a.manufacturer), _norm(a.name))),
        lambda o: full((_norm(o.get("serial_number")), _norm(o.get("model")), _norm(o.get("manufacturer")), _norm(o.get("name")))))
    run(lambda a: full((_norm(a.serial), _norm(a.model), _norm(a.manufacturer))),
        lambda o: full((_norm(o.get("serial_number")), _norm(o.get("model")), _norm(o.get("manufacturer")))))
    run(lambda a: full((_norm(a.serial),)), lambda o: full((_norm(o.get("serial_number")),)))
    run(lambda a: full((_norm(a.name),)), lambda o: full((_norm(o.get("name")),)))
    # Same maker and model, the name here longer than there ("Living Room TV 3C4D" for "Living Room TV",
    # "Bedroom TV 1A2B" for "TV" in the room Bedroom): the longest name that fits wins, each used once.
    cands = []
    for a in accessories:
        if a.key in matched:
            continue
        for o in o_accs:
            if o["id"] in taken or (_norm(a.model), _norm(a.manufacturer)) != (_norm(o.get("model")), _norm(o.get("manufacturer"))):
                continue
            mine = _norm(a.name)
            fits = [n for n in (_norm(rooms.get(o.get("room_id"), "") + (o.get("name") or "")), _norm(o.get("name"))) if n and n in mine]
            if fits:
                cands.append((max(len(n) for n in fits), a, o))
    for _, a, o in sorted(cands, key=lambda x: -x[0]):
        if a.key not in matched and o["id"] not in taken:
            matched[a.key] = o
            taken.add(o["id"])

    report = {"accessories": 0, "services": 0, "characteristics": 0, "skipped": 0,
              "new": [], "missing": [], "unmatched_services": [], "unmatched_characteristics": []}
    entries = layout.setdefault("accessories", {})
    for acc in accessories:
        o = matched.get(acc.key)
        if o is None:
            report["new"].append(f"{acc.name or acc.key} ({acc.manufacturer} {acc.model}, {acc.key})".replace("( ", "("))
            continue
        report["accessories"] += 1
        room = rooms.get(o.get("room_id"), "")
        e = entries[acc.key] = {"id": o["id"], "name": o.get("name") or acc.name, "room": room,
                                "services": {}, "characteristics": {}}
        theirs = [s for s in o_svcs.get(o["id"]) or []          # we publish no Accessory Information
                  if not _norm(s.get("type")).startswith("accessoryinformation")]
        s_pairs = _pair(acc.services, theirs, lambda s: (_norm(s.type), _norm(s.name)), lambda s: (_norm(s.get("type")), _norm(s.get("name"))))
        done_ours, done_theirs = {id(p[0]) for p in s_pairs}, {id(p[1]) for p in s_pairs}
        rest_o = [s for s in acc.services if id(s) not in done_ours]
        rest_t = [s for s in theirs if id(s) not in done_theirs]
        more = _pair(rest_o, rest_t, lambda s: _norm(s.type), lambda s: _norm(s.get("type")))
        s_pairs += more
        done_ours |= {id(p[0]) for p in more}
        done_theirs |= {id(p[1]) for p in more}
        rest_o = [s for s in acc.services if id(s) not in done_ours]
        rest_t = [s for s in theirs if id(s) not in done_theirs]
        if len(rest_o) == 1 and len(rest_t) == 1:      # one left on each side: the same one, named differently
            s_pairs.append((rest_o[0], rest_t[0]))
            rest_o, rest_t = [], []
        for s in rest_o:
            if extras:
                report["unmatched_services"].append(f"{e['room']}/{e['name']}: ours '{s.type}' has no counterpart")
            else:
                for c in s.chars:
                    e["characteristics"][str(c.iid)] = {"skip": True}
                    report["skipped"] += 1
        for s in rest_t:
            report["unmatched_services"].append(f"{e['room']}/{e['name']}: theirs '{s.get('type')}' has no counterpart")
        for svc, t in s_pairs:
            report["services"] += 1
            e["services"][str(svc.iid)] = {"id": t["id"], **({"name": t["name"]} if t.get("name") else {}),
                                           **({"type": t["type"]} if t.get("type") and t["type"] != svc.type else {})}
            t_chars = list(o_chars.get(t["id"]) or [])
            c_pairs = _pair(svc.chars, t_chars, lambda c: _norm(c.type), lambda c: _norm(c.get("type")))
            got_o, got_t = {id(p[0]) for p in c_pairs}, {id(p[1]) for p in c_pairs}
            left_o = [c for c in svc.chars if id(c) not in got_o]
            left_t = [c for c in t_chars if id(c) not in got_t]
            # same format and writability, and the only such pair left: the same characteristic
            for c in list(left_o):
                same = [t2 for t2 in left_t if t2.get("format") == c.format and bool(t2.get("writable")) == c.writable]
                mine = [c2 for c2 in left_o if c2.format == c.format and c2.writable == c.writable]
                if len(same) == 1 and len(mine) == 1:
                    c_pairs.append((c, same[0]))
                    left_o.remove(c)
                    left_t.remove(same[0])
            for c, t2 in c_pairs:
                report["characteristics"] += 1
                seg = (t2.get("topic") or "").rsplit("/", 1)[-1] or c.type
                item = {"id": t2["id"], "topic": seg}
                if t2.get("name"):
                    item["name"] = t2["name"]
                if t2.get("type") and t2["type"] != c.type:
                    item["type"] = t2["type"]             # their word for it, so the two feeds read the same
                e["characteristics"][str(c.iid)] = item
                parts = (t2.get("topic") or "").split("/")
                if len(parts) >= 4:                     # prefix/Room/Accessory/Characteristic: keep their spelling
                    e["room"], e["name"] = parts[-3], parts[-2]
            for t2 in left_t:
                report["unmatched_characteristics"].append(f"{e['room']}/{e['name']}: theirs '{t2.get('type')}' ({t2.get('topic')}) has no counterpart")
            for c in left_o:
                if extras:
                    report["unmatched_characteristics"].append(f"{e['room']}/{e['name']}: ours '{c.type}' ({c.short}) is new")
                else:
                    e["characteristics"][str(c.iid)] = {"skip": True}
                    report["skipped"] += 1
        if e["room"]:
            layout.setdefault("rooms", {})[e["room"]] = o.get("room_id") or make_id("room", e["room"])
    for o in o_accs:
        if o["id"] not in taken:
            report["missing"].append(f"{rooms.get(o.get('room_id'), '?')}/{o.get('name')} ({o.get('manufacturer') or ''} {o.get('model') or ''}, serial {o.get('serial_number') or '-'})")
    for sc in other.get("scenes") or []:
        layout.setdefault("scenes", {})[sc["name"]] = sc["id"]
    return layout, report


# ---------------------------------------------------------------------------- values
def encode(value, c: Char | None = None) -> str | None:
    """A characteristic's value as the feed's text: "1"/"0", "21.5", plain strings."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        if c is not None and c.format == "bool":
            return "1" if value else "0"
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        if f.is_integer():
            return str(int(f))
        return f"{round(f, 4):g}" if abs(f) < 1e15 else str(f)   # 21.299999237 (a float32) → 21.3
    return str(value)


def decode(payload: str, c: Char):
    """A /set payload → the value to write, checked against the characteristic. ValueError if it can't be."""
    text = str(payload).strip()
    fmt = c.format or "string"
    if fmt == "bool":
        low = text.lower()
        if low in ("1", "true", "on", "yes"):
            return True
        if low in ("0", "false", "off", "no"):
            return False
        raise ValueError("expected 1 or 0")
    if fmt in ("uint8", "uint16", "uint32", "uint64", "int", "float"):
        low = text.lower()
        if low in ("true", "on"):
            text = "1"
        elif low in ("false", "off"):
            text = "0"
        try:
            n = float(text)
        except ValueError:
            raise ValueError("expected a number") from None
        if n != n:
            raise ValueError("expected a number")
        if c.min is not None and n < c.min:
            raise ValueError(f"below the minimum ({c.min:g})")
        if c.max is not None and n > c.max:
            raise ValueError(f"above the maximum ({c.max:g})")
        if fmt == "float":
            return n
        if not n.is_integer():
            raise ValueError("expected a whole number")
        if fmt.startswith("uint") and n < 0:
            raise ValueError("can't be negative")
        return int(n)
    return text
