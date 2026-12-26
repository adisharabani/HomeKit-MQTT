"""The HAP side: find the home's accessories on the LAN, open an encrypted session to each with the
controller identity, list them, follow their events, poll what doesn't send events, write values.

One `Link` per paired accessory (a bridge and everything behind it is one). Each runs on its own,
so an accessory that's off or misbehaving never holds up the others; a failed link is retried with
a growing pause. aiohomekit does the protocol (Pair-Verify, the encrypted channel, reconnecting when
the accessory moves to another address or port).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from aiohomekit import hkjson
from aiohomekit.characteristic_cache import CharacteristicCacheMemory
from aiohomekit.controller.ip import IpController
from aiohomekit.controller.ip.pairing import IpPairing
from aiohomekit.exceptions import (
    AccessoryDisconnectedError,
    AuthenticationError,
    HomeKitException,
    HttpErrorResponse,
    HttpException,
    IncorrectPairingIdError,
    InvalidSignatureError,
)
from aiohomekit.http import HttpContentTypes
from aiohomekit.zeroconf import HAP_TYPE_TCP, ZeroconfServiceListener
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

from .config import Config
from .identity import Controller, Identity, add_homebridge, problems_text
from .layout import Accessory, Char, parse_accessories

log = logging.getLogger("homekit_mqtt.hap")

KEY_RETRY = 30.0       # a paired accessory without a key: look at Homebridge's pairing files again after this…
KEY_GIVE_UP = 300.0    # …until this long after it showed up, then warn about it once
TICK = 5.0            # seconds between looks at a link (connected? time to poll?)
CHUNK = 40            # characteristics per read request
RETRY_MIN, RETRY_MAX = 5.0, 300.0
RETRY_REFUSED = 900.0  # an accessory that refuses every identity: nothing a quick retry would change
IO_TIMEOUT = 20.0


AIRPLAY = "_airplay._tcp.local."


class Refused(Exception):
    """The accessory doesn't accept any of our controller identities, or isn't the one we have a key for."""


class WriteError(Exception):
    pass


class Link:
    def __init__(self, accessory_id: str) -> None:
        self.id = accessory_id.lower()
        self.name = self.id            # the advertised name, once seen
        self.model = ""
        self.addresses: list[str] = []
        self.pairing: IpPairing | None = None
        self.controller: Controller | None = None
        self.accessories: list[Accessory] = []
        self.listing: list[dict] = []    # as the accessory sent it
        self.connected = False
        self.relist = asyncio.Event()
        self.task: asyncio.Task | None = None

    def chars(self) -> list[Char]:
        return [c for a in self.accessories for c in a.chars]

    def __repr__(self) -> str:
        return f"{self.name} ({self.id})"


class Home:
    """All the links. Callbacks (plain functions, called on the event loop):
        on_listing(link)                  the link's accessories were (re)listed; initial values are in them
        on_values(link, {(aid, iid): value}, live)   values read, or (live) pushed by the accessory
        on_reachable(link, bool)
    """

    def __init__(self, identity: Identity, cfg: Config, *, on_listing: Callable, on_values: Callable,
                 on_reachable: Callable, zeroconf: AsyncZeroconf | None = None) -> None:
        self.identity, self.cfg = identity, cfg
        self.on_listing, self.on_values, self.on_reachable = on_listing, on_values, on_reachable
        self.links: dict[str, Link] = {}
        self._own_zeroconf = zeroconf is None
        self.zeroconf = zeroconf
        self.controller: IpController | None = None
        self._preferred: Controller | None = None
        self._started = 0.0
        self.hosts: dict[str, str] = {}             # IP address → the AirPlay name announced from it
        self._lookups: set[asyncio.Task] = set()
        self._differ_warned: set[str] = set()
        self._unkeyed: dict[str, float] = {}       # paired accessory without a key → when we first saw it
        self._unkeyed_warned: set[str] = set()
        self._key_scan = float("-inf")             # when Homebridge's pairing files were last read
        self._key_problems: list[str] = []         # what couldn't be read of them then

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self.zeroconf is None:
            self.zeroconf = AsyncZeroconf()
            # aiohomekit follows a browser for HAP services that someone else must have started
            self._browser = AsyncServiceBrowser(self.zeroconf.zeroconf, [HAP_TYPE_TCP], listener=ZeroconfServiceListener())
            # a HomePod's HAP side is called "HomePodSensor 123456"; its AirPlay side carries the name
            # it has in the Home app, from the same address
            self._airplay = AsyncServiceBrowser(self.zeroconf.zeroconf, [AIRPLAY], handlers=[self._airplay_seen])
        self.controller = IpController(char_cache=CharacteristicCacheMemory(), zeroconf_instance=self.zeroconf)
        await self.controller.async_start()
        self._started = time.monotonic()

    async def stop(self) -> None:
        for link in self.links.values():
            if link.task:
                link.task.cancel()
        await asyncio.gather(*(l.task for l in self.links.values() if l.task), return_exceptions=True)
        if self.controller:
            await self.controller.async_stop()
        if self._own_zeroconf and self.zeroconf:
            await self._browser.async_cancel()
            await self._airplay.async_cancel()
            await self.zeroconf.async_close()

    def _airplay_seen(self, zeroconf, service_type, name, state_change) -> None:
        if state_change is ServiceStateChange.Removed:
            return

        async def look() -> None:
            info = AsyncServiceInfo(service_type, name)
            if not await info.async_request(zeroconf, 3000):
                return
            host = name[: -len(service_type) - 1] if name.endswith("." + service_type) else name
            changed = False
            for ip in info.parsed_addresses():
                changed |= self.hosts.get(ip) != host
                self.hosts[ip] = host
            if changed:
                for link in self.links.values():
                    if link.accessories and self._name_hosts(link):
                        self.on_listing(link)

        task = asyncio.create_task(look())
        self._lookups.add(task)
        task.add_done_callback(self._lookups.discard)

    def _name_hosts(self, link: Link) -> bool:
        """Give a device that is one accessory (not a bridge) the AirPlay name at its address."""
        if len(link.accessories) != 1:
            return False
        host = next((self.hosts[ip] for ip in link.addresses if ip in self.hosts), "")
        changed = link.accessories[0].host != host
        link.accessories[0].host = host
        return changed

    def discovered(self) -> dict[str, object]:
        """Accessory id → what it advertises (name, model, addresses, port), for everything on the LAN."""
        return {k.lower(): d.description for k, d in (self.controller.discoveries if self.controller else {}).items()}

    def add_homebridge(self) -> list[str]:
        """Take the keys of Homebridge bridges we're paired with that we don't know yet (a new child bridge)."""
        self._key_problems = problems = []
        try:
            added, differ = add_homebridge(self.identity, self.cfg.homebridge, problems)
        except Exception:
            log.exception("reading Homebridge's pairing files")
            return []
        if added:
            log.info("Homebridge: added the key of %d bridge%s: %s", len(added), "" if len(added) == 1 else "s",
                     ", ".join(added))
        for raw in differ:
            if raw not in self._differ_warned:
                self._differ_warned.add(raw)
                log.warning("Homebridge: %s has a different key from the identity file's; using the identity file's", raw)
        return added

    def check_unkeyed(self, seen: dict[str, object], now: float) -> None:
        """An accessory that is paired (with a home) but that we hold no key for: most likely a Homebridge
        bridge just added to Home. Read Homebridge's pairing files for it at once, then every KEY_RETRY
        (Homebridge may save the pairing a moment later); after KEY_GIVE_UP, warn once."""
        unkeyed = {aid: d for aid, d in seen.items() if aid not in self.identity.accessories
                   and not int(getattr(d, "status_flags", 1)) & 1 and self.cfg.wanted(aid, getattr(d, "name", ""))}
        for aid in list(self._unkeyed):
            if aid not in unkeyed:          # got its key, unpaired, or gone
                del self._unkeyed[aid]
        if not unkeyed:
            return
        fresh = [aid for aid in unkeyed if aid not in self._unkeyed]
        for aid in fresh:
            self._unkeyed[aid] = now
        retrying = [aid for aid in unkeyed if now - self._unkeyed[aid] < KEY_GIVE_UP]
        if self.cfg.homebridge and (fresh or (retrying and now - self._key_scan >= KEY_RETRY)):
            self._key_scan = now
            self.add_homebridge()
        for aid, d in unkeyed.items():
            if aid in self.identity.accessories or aid in self._unkeyed_warned:
                continue
            if now - self._unkeyed[aid] >= KEY_GIVE_UP or not self.cfg.homebridge:
                self._unkeyed_warned.add(aid)
                if not self.cfg.homebridge:
                    where = ""
                elif self._key_problems:
                    where = f", and Homebridge's pairing files couldn't all be read ({problems_text(self._key_problems)})"
                else:
                    where = " or in Homebridge's pairing files (not paired with our controller?)"
                log.warning("%s (%s, %s): paired with a home, but there is no key for it in the identity file%s",
                            getattr(d, "name", "?"), getattr(d, "model", "?"), aid, where)

    async def run(self) -> None:
        """Start a link for each accessory we hold a key for, as it shows up on the network."""
        warned = False
        while True:
            seen = self.discovered()
            self.check_unkeyed(seen, time.monotonic())
            for aid in self.identity.accessories:
                if aid in self.links or aid not in seen:
                    continue
                desc = seen[aid]
                if not self.cfg.wanted(aid, desc.name):
                    continue
                link = self.links[aid] = Link(aid)
                link.name, link.model = desc.name, desc.model
                link.task = asyncio.create_task(self._supervise(link), name=f"link {desc.name}")
            if not warned and time.monotonic() - self._started > 60:
                warned = True
                missing = [a for a in self.identity.accessories if a not in seen]
                if missing:
                    log.warning("%d accessor%s in the identity file not seen on the network (off, on Bluetooth/Thread "
                                "only, or gone): %s", len(missing), "y" if len(missing) == 1 else "ies", ", ".join(missing))
            await asyncio.sleep(TICK)

    # ------------------------------------------------------------------ one link
    async def _supervise(self, link: Link) -> None:
        delay = RETRY_MIN
        while True:
            started = time.monotonic()
            try:
                await self._session(link)
            except asyncio.CancelledError:
                await self._close(link)
                raise
            except Refused as e:
                log.error("%s: %s", link, e)
                delay = RETRY_REFUSED
            except (HomeKitException, OSError, asyncio.TimeoutError) as e:
                log.warning("%s: %s", link, str(e) or type(e).__name__)
            except Exception:
                log.exception("%s: unexpected error", link)
            await self._close(link)
            if time.monotonic() - started > 120 and delay != RETRY_REFUSED:
                delay = RETRY_MIN                    # it worked for a while: start the pauses over
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX) if delay != RETRY_REFUSED else RETRY_MIN

    async def _close(self, link: Link) -> None:
        self._reachable(link, False)
        pairing, link.pairing = link.pairing, None
        if pairing is not None:
            try:
                await asyncio.wait_for(pairing.shutdown(), 10)
            except (Exception, asyncio.TimeoutError):
                pass
            if self.controller and self.controller.pairings.get(link.id) is pairing:
                self.controller.pairings.pop(link.id, None)

    def _reachable(self, link: Link, ok: bool) -> None:
        if link.connected != ok:
            link.connected = ok
            log.info("%s: %s", link, "connected" if ok else "disconnected")
            self.on_reachable(link, ok)

    async def _connect(self, link: Link) -> list[dict]:
        """Open a session with the first controller identity the accessory accepts; return its listing."""
        desc = self.discovered().get(link.id)
        if desc is None:
            raise AccessoryDisconnectedError("not on the network")
        link.name, link.model = desc.name, desc.model
        link.addresses = [str(a) for a in desc.addresses]
        controllers = sorted(self.identity.controllers, key=lambda c: c is not (link.controller or self._preferred))
        raw = self.identity.raw_id(link.id)
        ids = list(dict.fromkeys([raw, raw.upper(), raw.lower()]))
        last: Exception | None = None
        for ctrl in controllers:
            for accessory_id in ids:
                data = {"Connection": "IP", "AccessoryPairingID": accessory_id,
                        "AccessoryLTPK": self.identity.accessories[link.id],
                        "iOSPairingId": ctrl.pairing_id, "iOSDeviceLTPK": ctrl.public, "iOSDeviceLTSK": ctrl.private,
                        "AccessoryIP": desc.address, "AccessoryIPs": list(desc.addresses), "AccessoryPort": desc.port}
                pairing = self.controller.load_pairing(link.id, data)
                try:
                    listing = await asyncio.wait_for(pairing.list_accessories_and_characteristics(), IO_TIMEOUT + 15)
                except (HomeKitException, OSError, asyncio.TimeoutError) as e:
                    cause = pairing.connection.last_connector_error or e
                    try:
                        await asyncio.wait_for(pairing.shutdown(), 10)
                    except (Exception, asyncio.TimeoutError):
                        pass
                    self.controller.pairings.pop(link.id, None)
                    if isinstance(cause, InvalidSignatureError):
                        raise Refused("it isn't the accessory we hold a key for (its key changed: was it reset "
                                      "and added to the home again? export the keys again)") from None
                    if isinstance(cause, IncorrectPairingIdError):
                        last = cause
                        continue                     # the id's spelling: try the next
                    if isinstance(cause, AuthenticationError):
                        last = cause
                        break                        # this identity isn't on its list: try the next
                    raise
                link.pairing, link.controller = pairing, ctrl
                self._preferred = self._preferred or ctrl
                return listing
        if isinstance(last, IncorrectPairingIdError):
            raise Refused("something else answers at its address under another id")
        raise Refused("it accepts none of the controller identities in the identity file "
                      "(removed from the home, or the keys are from another home)")

    def _poll_keys(self, link: Link, everything: bool) -> list[tuple[int, int]]:
        def always(model: str) -> bool:      # models whose events can't be relied on (HomePod sensors)
            return any(model.lower().startswith(m.lower()) for m in self.cfg.poll_all_models)

        whole = everything or always(link.model)
        return [c.key for a in link.accessories for c in a.chars
                if c.readable and not c.button and (whole or not c.events or always(a.model))]

    async def _read(self, link: Link, keys: list[tuple[int, int]]) -> None:
        for i in range(0, len(keys), CHUNK):
            got = await asyncio.wait_for(link.pairing.get_characteristics(keys[i:i + CHUNK]), IO_TIMEOUT)
            values = {k: v["value"] for k, v in got.items() if isinstance(v, dict) and "value" in v}
            if values:
                self.on_values(link, values, False)

    async def _list(self, link: Link, listing: list[dict] | None = None) -> None:
        if listing is None:
            listing = await asyncio.wait_for(link.pairing.list_accessories_and_characteristics(), IO_TIMEOUT + 15)
        link.listing = listing
        link.accessories = parse_accessories(link.id, listing)
        self._name_hosts(link)
        self.on_listing(link)
        evented = [c.key for c in link.chars() if c.events]
        if evented:
            await asyncio.wait_for(link.pairing.subscribe(evented), IO_TIMEOUT + 15)

    async def _session(self, link: Link) -> None:
        listing = await self._connect(link)
        pairing = link.pairing

        def event(data: dict) -> None:
            values = {k: v["value"] for k, v in data.items() if isinstance(v, dict) and "value" in v}
            if values:
                self.on_values(link, values, True)

        undo = [pairing.dispatcher_connect(event),
                pairing.dispatcher_connect_config_changed(lambda _n: link.relist.set())]
        try:
            link.relist.clear()
            await self._list(link, listing)
            self._reachable(link, True)
            log.info("%s: %d accessor%s, %d values", link, len(link.accessories),
                     "y" if len(link.accessories) == 1 else "ies", len(link.chars()))
            now = time.monotonic()
            next_poll, next_refresh, down_since = now + self.cfg.poll, now + self.cfg.refresh, None
            while True:
                try:
                    await asyncio.wait_for(link.relist.wait(), TICK)
                except asyncio.TimeoutError:
                    pass
                now = time.monotonic()
                if not pairing.is_connected:
                    self._reachable(link, False)
                    down_since = down_since or now
                    if now - down_since > 600:
                        raise AccessoryDisconnectedError("gone for 10 minutes; starting over")
                    try:        # aiohomekit reconnects by itself; this only waits for it
                        await asyncio.wait_for(pairing._ensure_connected(), 15)
                    except (HomeKitException, OSError, asyncio.TimeoutError):
                        continue
                if down_since is not None or link.relist.is_set():
                    # back after a gap, or the accessory says its layout changed: list it again
                    # (that also brings every current value, and the missed changes with them)
                    down_since = None
                    link.relist.clear()
                    await self._list(link)
                    self._reachable(link, True)
                    next_poll = now + self.cfg.poll
                    continue
                if self.cfg.refresh and now >= next_refresh:
                    await self._read(link, self._poll_keys(link, True))
                    next_refresh, next_poll = now + self.cfg.refresh, now + self.cfg.poll
                elif now >= next_poll:
                    await self._read(link, self._poll_keys(link, False))
                    next_poll = now + self.cfg.poll
        finally:
            for u in undo:
                u()

    # ------------------------------------------------------------------ a camera's still
    async def image(self, pairing_id: str, aid: int, width: int, height: int) -> bytes:
        link = self.links.get(pairing_id.lower())
        if link is None or link.pairing is None or not link.connected:
            raise WriteError("the camera isn't reachable")
        return await asyncio.wait_for(self._image(link, aid, width, height), IO_TIMEOUT)

    async def _image(self, link, aid: int, width: int, height: int) -> bytes | None:
        """POST /resource, as aiohomekit's pairing.image does, but saying the picture is for an event (reason 1),
        as a home hub does when a camera sees movement. Without a reason a bridge may answer with a picture it
        took earlier: Scrypted keeps one for 4 s and hands it out at once (so the first picture of an alert
        showed the scene before it), and only an event gets a fresh one. An accessory that refuses the reason
        (its event snapshots are switched off) is asked the plain way, from then on."""
        pairing, plain = link.pairing, getattr(link, "plain_image", None)
        if plain is None:
            plain = link.plain_image = set()
        await pairing._ensure_connected()
        for event in ((False,) if aid in plain else (True, False)):
            body = {"aid": aid, "resource-type": "image", "image-width": width, "image-height": height}
            if event:
                body["reason"] = 1
            try:
                resp = await pairing.connection.post("/resource", content_type=HttpContentTypes.JSON, body=hkjson.dump_bytes(body))
            except (HttpException, HttpErrorResponse):      # it said no
                continue
            except AccessoryDisconnectedError:
                return None
            if resp.body and bytes(resp.body[:2]) == b"\xff\xd8":
                if not event and aid not in plain:
                    plain.add(aid)
                    log.info("%s: accessory %d gives no event pictures; asking the plain way", link.name, aid)
                return resp.body
        return None

    # ------------------------------------------------------------------ writing
    async def write(self, pairing_id: str, aid: int, iid: int, value) -> None:
        link = self.links.get(pairing_id.lower())
        if link is None or link.pairing is None or not link.connected:
            raise WriteError("the accessory isn't reachable")
        try:
            result = await asyncio.wait_for(link.pairing.put_characteristics([(aid, iid, value)]), IO_TIMEOUT)
        except asyncio.TimeoutError:
            raise WriteError("the accessory didn't answer") from None
        except (HomeKitException, OSError) as e:
            raise WriteError(str(e) or type(e).__name__) from None
        bad = result.get((aid, iid)) if result else None
        if bad:
            raise WriteError(str(bad.get("description") or bad.get("status")))
