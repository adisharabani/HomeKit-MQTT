"""HomeKit ↔ MQTT: the feed, and the glue between the accessories (hap.py) and the broker.

Published (retained unless noted), under the configured prefix (default pikit/):
    <prefix><Room>/<Accessory>/<Characteristic>   the value, plain text ("1", "21.5")
    <prefix><Room>/<Accessory>/$reachable         "1" / "0"
    <prefix>$structure                            JSON: rooms, accessories (id, room_id, name, manufacturer,
                                                  model, serial_number), services, characteristics (id, topic,
                                                  type, format, units, min/max/step, writable), scenes
    <prefix>$status                               "online" / "offline" (the MQTT last will)
    <prefix>$error                                {"topic", "value", "error"}: a /set that couldn't be
                                                  applied  (not retained)
and applies:
    <value topic>/set                             write the characteristic
    <prefix>$scenes/<name>/set                    run a scene from the config (a list of writes)

A value is published when it changes. A button ("Programmable Switch Event") is published every time
it is pressed, the same value again, and never from a read: only a live event is a press.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
from typing import Awaitable, Callable

import aiomqtt

from .config import Config
from .hap import Home, Link, WriteError
from .identity import Identity
from .snapshots import Snapshots
from .layout import (Accessory, Char, apply_layout, decode, empty_layout, encode, make_id, parse_accessories,
                     structure, without_values)

log = logging.getLogger("homekit_mqtt.bridge")

STRUCTURE_SETTLE = 2.0     # seconds of quiet after a listing before $structure is published
FIRST_RUN_HOLD = 25.0      # with no accessories remembered from before: wait this long for them all to answer


def load_layout(path: str) -> dict:
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return empty_layout()
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a layout file")
    for k, v in empty_layout().items():
        data.setdefault(k, v)
    return data


def save_layout(path: str, layout: dict) -> None:
    tmp = path + ".new"
    with open(tmp, "w") as f:
        json.dump(layout, f, indent=1, ensure_ascii=False, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


class Feed:
    """What is published, and what a command does. No I/O of its own:
        publish(topic, payload, retain)   is called for every message to send (payload None: clear it)
        write(pairing, aid, iid, value)   (async) writes a characteristic
    """

    def __init__(self, cfg: Config, layout: dict, publish: Callable[[str, str | None, bool], None],
                 write: Callable[[str, int, int, object], Awaitable[None]],
                 save: Callable[[dict], None] | None = None) -> None:
        self.cfg, self.layout, self.publish, self.write, self.save = cfg, layout, publish, write, save
        self.prefix = cfg.mqtt.prefix
        self.listed: dict[str, list[Accessory]] = {}        # link id → its accessories
        self.reach: dict[str, bool] = {}                    # link id → connected
        self.by_key: dict[tuple[str, int, int], Char] = {}
        self.by_topic: dict[str, Char] = {}
        self.values: dict[str, str] = {}                    # topic (no prefix) → last published text
        self.paths: dict[str, str] = {}                     # accessory key → Room/Accessory, as published
        self.reach_sent: dict[str, str] = {}                # Room/Accessory → the $reachable last published
        self.structure_due = False

    # ------------------------------------------------------------------ from the accessories
    def scenes(self) -> dict[str, str]:
        known = self.layout.get("scenes") or {}
        return {name: known.get(name) or make_id("scene", name) for name in self.cfg.scenes}

    def listing(self, link_id: str, accessories: list[Accessory], connected: bool = True) -> None:
        self.listed[link_id] = accessories
        self.reach[link_id] = connected
        everything = [a for accs in self.listed.values() for a in accs]
        if apply_layout(everything, self.layout, self.cfg.default_room) and self.save:
            self.save(self.layout)
        by_key = {(c.pairing, c.aid, c.iid): c for a in everything for c in a.chars}
        by_topic = {c.topic: c for c in by_key.values()}
        for topic in set(self.by_topic) - set(by_topic):          # gone, renamed or moved: clear the old topic
            self.values.pop(topic, None)          # the broker may still hold it from an earlier run
            self.publish(self.prefix + topic, None, True)
        paths = {a.key: a.path for a in everything}
        for key, path in self.paths.items():
            if paths.get(key) != path and path not in paths.values():
                self.reach_sent.pop(path, None)
                self.publish(f"{self.prefix}{path}/$reachable", None, True)
        self.by_key, self.by_topic, self.paths = by_key, by_topic, paths
        self.structure_due = True
        self._reach(accessories, connected)
        for a in accessories:
            for c in a.chars:
                if not c.button:
                    self._value(c, c.value, live=False)

    def _reach(self, accessories: list[Accessory], ok: bool) -> None:
        text = "1" if ok else "0"
        for a in accessories:
            if self.reach_sent.get(a.path) != text:
                self.reach_sent[a.path] = text
                self.publish(f"{self.prefix}{a.path}/$reachable", text, True)

    def structure_json(self) -> str:
        everything = [a for accs in self.listed.values() for a in accs]
        return json.dumps(structure(everything, self.scenes(), self.prefix), ensure_ascii=False, separators=(",", ":"))

    def publish_structure(self) -> None:
        self.structure_due = False
        if self.listed:                 # never an empty layout: a reader would drop the whole house
            self.publish(self.prefix + "$structure", self.structure_json(), True)

    def _value(self, c: Char, value, live: bool) -> None:
        text = encode(value, c)
        if text is None:
            return
        if c.button:
            if live:
                self.values[c.topic] = text
                self.publish(self.prefix + c.topic, text, True)
            return
        if self.values.get(c.topic) != text:
            self.values[c.topic] = text
            self.publish(self.prefix + c.topic, text, True)

    def on_values(self, link_id: str, values: dict[tuple[int, int], object], live: bool) -> None:
        for (aid, iid), value in values.items():
            c = self.by_key.get((link_id, aid, iid))
            if c is not None:
                self._value(c, value, live)

    def reachable(self, link_id: str, ok: bool) -> None:
        self.reach[link_id] = ok
        self._reach(self.listed.get(link_id, []), ok)

    def stale(self, retained: set[str]) -> list[str]:
        """Of the retained topics the broker holds under our prefix, the ones that are no longer part
        of the feed (an accessory renamed, moved to another room, or gone since an earlier run)."""
        paths = set(self.paths.values())
        out = []
        for topic in retained:
            rel = topic[len(self.prefix):]
            if not topic.startswith(self.prefix) or rel.startswith("$") or rel.endswith("/set"):
                continue
            if rel in self.by_topic or (rel.endswith("/$reachable") and rel[: -len("/$reachable")] in paths):
                continue
            out.append(topic)
        return sorted(out)

    def everything(self) -> list[tuple[str, str]]:
        """All retained messages as they stand (for a fresh broker connection)."""
        if not self.listed or self.structure_due:
            out = []                    # the layout isn't settled yet: it follows when it is
        else:
            out = [(self.prefix + "$structure", self.structure_json())]
        for link_id, accs in self.listed.items():
            out += [(f"{self.prefix}{a.path}/$reachable", "1" if self.reach.get(link_id) else "0") for a in accs]
        out += [(self.prefix + t, v) for t, v in self.values.items()]
        return out

    # ------------------------------------------------------------------ commands
    def _error(self, topic: str, value: str, error: str) -> None:
        log.warning("%s = %r not applied: %s", topic, value, error)
        self.publish(self.prefix + "$error", json.dumps({"topic": topic, "value": value, "error": error}), False)

    async def _set(self, c: Char, payload: str) -> str | None:
        """Write one characteristic; the error text if it couldn't be."""
        if self.cfg.read_only:
            return "this bridge is read-only (read_only: true in its config)"
        if not c.writable:
            return "this value can't be changed"
        try:
            value = decode(payload, c)
        except ValueError as e:
            return str(e)
        try:
            await self.write(c.pairing, c.aid, c.iid, value)
        except WriteError as e:
            return str(e)
        return None

    async def command(self, topic: str, payload: str) -> None:
        """A message on …/set."""
        if not topic.startswith(self.prefix) or not topic.endswith("/set"):
            return
        target = topic[len(self.prefix):-len("/set")]
        if target.startswith("$scenes/"):
            name = target[len("$scenes/"):]
            actions = self.cfg.scenes.get(name)
            if actions is None:
                return self._error(topic[:-4], payload, "no such scene in this bridge's config")
            for rel, value in actions.items():
                c = self.by_topic.get(rel)
                err = "no such value (yet)" if c is None else await self._set(c, encode(value) or "")
                if err:
                    self._error(self.prefix + rel, str(value), f"scene {name}: {err}")
            return
        c = self.by_topic.get(target)
        if c is None:
            return self._error(topic[:-4], payload, "no such value")
        err = await self._set(c, payload)
        if err:
            self._error(topic[:-4], payload, err)


class Bridge:
    def __init__(self, cfg: Config, identity: Identity) -> None:
        self.cfg, self.identity = cfg, identity
        self.queue: asyncio.Queue[tuple[str, str | None, bool]] = asyncio.Queue()
        self.connected = False
        self._save_warned = False
        self.feed = Feed(cfg, load_layout(cfg.layout_path), self._publish, self._write, self._save)
        self.home = Home(identity, cfg, on_listing=self._on_listing, on_values=self._on_values,
                         on_reachable=self._on_reachable)
        self.snapshots = Snapshots(cfg.snapshots, cfg.snapshot_dir, cfg.mqtt.prefix, self.home.image,
                                   self._publish) if cfg.snapshots.enabled else None
        if self.snapshots:
            self.snapshots.motion_out = lambda link_id, aid, iid, v: self.feed.on_values(link_id, {(aid, iid): v}, True)
        self._structure_timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task] = set()
        self._started: float | None = None
        self._retained: set[str] = set()     # retained topics found on the broker under our prefix
        # The accessories as last listed, kept on disk: one that's off when we start is still part of
        # the house (unreachable), not gone from it.
        self.cache_path = os.path.join(cfg.state, "accessories.json")
        self.cache: dict[str, dict] = self._load_cache()
        self._cache_saved = json.dumps(self.cache, sort_keys=True)
        for link_id, entry in self.cache.items():
            if link_id in identity.accessories and cfg.wanted(link_id, entry.get("name", "")):
                self.feed.listing(link_id, parse_accessories(link_id, entry.get("listing") or []), False)
        self._hold = not self.feed.listed
        self.feed.structure_due = False          # what was remembered is a settled layout

    def _load_cache(self) -> dict[str, dict]:
        try:
            with open(self.cache_path) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _settled(self) -> None:
        self.feed.publish_structure()
        old = self.feed.stale(self._retained)
        self._retained.clear()
        for topic in old:
            self._publish(topic, None, True)
        if old:
            log.info("cleared %d retained topics that are no longer part of the feed", len(old))
        text = json.dumps(self.cache, sort_keys=True)
        if text != self._cache_saved:
            try:
                os.makedirs(self.cfg.state, exist_ok=True)
                with open(self.cache_path + ".new", "w") as f:
                    f.write(text)
                os.replace(self.cache_path + ".new", self.cache_path)
                self._cache_saved = text
            except OSError as e:
                log.debug("can't save %s: %s", self.cache_path, e)

    # ------------------------------------------------------------------ callbacks
    def _publish(self, topic: str, payload: str | None, retain: bool) -> None:
        if self.connected:                       # while the broker is away the feed keeps the state;
            self.queue.put_nowait((topic, payload, retain))   # everything is sent again on reconnect

    async def _write(self, pairing: str, aid: int, iid: int, value) -> None:
        await self.home.write(pairing, aid, iid, value)

    def _save(self, layout: dict) -> None:
        try:
            os.makedirs(self.cfg.state, exist_ok=True)
            save_layout(self.cfg.layout_path, layout)
        except OSError as e:
            if not self._save_warned:
                self._save_warned = True
                log.warning("can't save the layout (%s): ids of new accessories are still stable, but their names "
                            "and rooms can't be edited", e)

    def _on_listing(self, link: Link) -> None:
        self.feed.listing(link.id, link.accessories, True)
        if self.snapshots:
            self.snapshots.set_cameras(link.id, link.listing)
            self.snapshots.listing(self.feed.listed)
        self.cache[link.id] = {"name": link.name, "model": link.model, "listing": without_values(link.listing)}
        loop = asyncio.get_running_loop()
        delay = STRUCTURE_SETTLE
        if self._hold and self._started is not None:
            delay = max(delay, self._started + FIRST_RUN_HOLD - loop.time())
        if self._structure_timer:
            self._structure_timer.cancel()
        self._structure_timer = loop.call_later(delay, self._settled)

    def _on_values(self, link: Link, values: dict, live: bool) -> None:
        if self.snapshots:       # (a camera's motion may be published as its clean alert instead: snapshots.py)
            values = self.snapshots.on_values(link.id, values, live)
        self.feed.on_values(link.id, values, live)

    def _on_reachable(self, link: Link, ok: bool) -> None:
        self.feed.reachable(link.id, ok)

    # ------------------------------------------------------------------ MQTT
    async def _mqtt(self) -> None:
        m, prefix = self.cfg.mqtt, self.cfg.mqtt.prefix
        while True:
            try:
                async with aiomqtt.Client(
                        hostname=m.host, port=m.port, username=m.username, password=m.password, identifier=m.client_id,
                        tls_context=ssl.create_default_context() if m.tls else None,
                        will=aiomqtt.Will(prefix + "$status", "offline", qos=1, retain=True)) as client:
                    log.info("connected to the broker at %s:%d, publishing under %s", m.host, m.port, prefix)
                    await client.subscribe(prefix + "+/+/+/set", qos=1)
                    await client.subscribe(prefix + "$scenes/+/set", qos=1)
                    await client.subscribe(prefix + "#")       # what the broker still holds from earlier runs
                    while not self.queue.empty():
                        self.queue.get_nowait()
                    await client.publish(prefix + "$status", "online", qos=1, retain=True)
                    for topic, payload in self.feed.everything():
                        await client.publish(topic, payload, retain=True)
                    self.connected = True
                    sender = asyncio.create_task(self._send(client))
                    try:
                        async for msg in client.messages:
                            if not str(msg.topic).endswith("/set"):
                                if msg.retain and msg.payload:
                                    self._retained.add(str(msg.topic))
                                continue
                            if msg.retain:
                                continue             # a command from before we started isn't one for now
                            payload = msg.payload.decode("utf-8", "replace") if isinstance(msg.payload, (bytes, bytearray)) else str(msg.payload)
                            task = asyncio.create_task(self._command(str(msg.topic), payload))
                            self._tasks.add(task)
                            task.add_done_callback(self._tasks.discard)
                    except asyncio.CancelledError:
                        # stopping: say so ourselves (the last will is only for a connection that drops)
                        try:
                            await asyncio.wait_for(client.publish(prefix + "$status", "offline", qos=1, retain=True), 3)
                        except (aiomqtt.MqttError, asyncio.TimeoutError):
                            pass
                        raise
                    finally:
                        sender.cancel()
            except aiomqtt.MqttError as e:
                log.warning("broker: %s; trying again in 5 s", e)
            finally:
                self.connected = False
            await asyncio.sleep(5)

    async def _command(self, topic: str, payload: str) -> None:
        if self.snapshots and await self.snapshots.command(topic, payload):
            return
        await self.feed.command(topic, payload)

    async def _send(self, client: aiomqtt.Client) -> None:
        while True:
            topic, payload, retain = await self.queue.get()
            await client.publish(topic, payload if payload is not None else b"", retain=retain)

    async def run(self) -> None:
        await self.home.start()
        self._started = asyncio.get_running_loop().time()
        try:
            await asyncio.gather(self._mqtt(), self.home.run(), *([self.snapshots.run()] if self.snapshots else []))
        finally:
            await self.home.stop()
