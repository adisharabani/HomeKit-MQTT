"""Camera pictures: a still from a HomeKit camera when it sees movement (or its bell is pressed), and on request.

While a camera keeps seeing movement a picture is saved every `every` seconds (for `burst` seconds at most), so
one motion alert is a short run of pictures, a few seconds apart. A ring is part of that run: it joins the one
going on (a picture at once) or starts one, the run goes on for BELL_AFTER seconds at least, and its pictures of
that time are kept as "-bell" (whoever rang is often not in view yet as it rings). They are judged like the others,
so someone at the bell makes a clean alert too.

A camera is an accessory with a Camera RTP Stream Management service; HAP gives a still of what it sees now
(POST /resource), nothing from the past, so the past is what was saved here:

    <dir>/<Room>/<Accessory>/<YYYY-MM-DD>/<HHMMSS>-<motion|bell>.jpg     kept `days` days, `per_day` a day at most
    <dir>/<Room>/<Accessory>/latest.jpg                                  the last one asked for

    <prefix>$snapshot/<Room>/<Accessory>/set   (payload: any request id)  takes one now (…-request.jpg), then
    <prefix>$snapshot/<Room>/<Accessory>       {"ok", "file", "time", "reason", "id"}   (also after each saved one)

Every picture gets a change score and a verdict, "does it show a real change?" (camscore.py), and from those each
camera gets clean motion alerts. A camera's own motion sensor is noise (a doorbell's says "movement" hundreds of
times a night, for seconds each, with nothing in the picture), so a clean alert always needs a picture that shows
a real change:

    a Ring camera ("kind": "ring")    says "movement" for a fixed 30 s and then nothing for about a minute, whatever
        happens. So its pictures go on for RING_WINDOW seconds, or until the scene is quiet again (QUIET pictures
        in a row with no real change, RING_MIN seconds at least, and its sensor no longer saying movement); its clean alert runs from the first picture
        with a real change to the last one. No real change: no clean alert. A run that saw real movement and
        ends with something new still in view (a car that parked, its driver not out yet) is watched for WATCH
        seconds more, the alert off; the first sign of movement (a picture, or the sensor) starts it again.
    an Apple camera ("kind": "apple") its clean alert starts with the first picture that shows a real change while
        its sensor says "movement", and ends with the sensor's. No real change: no clean alert, however long
        the sensor goes on.

        After that its stills are asked for until the sensor can go off again (_stills): one every 10 s or so, so
        somebody quick may pass between two, but somebody who stays a little makes the alert.

        With its live stream's address in the config ("live") its sensor only starts the run (_live): the pictures
        then come from the stream itself, one every 2 s, until LIVE_QUIET seconds after the last real change.
        While its video is watched the sensor says nothing, so the stream is open only while its pictures are judged.

    <dir>/<Room>/<Accessory>/<YYYY-MM-DD>.alerts.json     {"raw": [[start, seconds], …], "clean": [[start, seconds], …]}
    <dir>/settings.json                                   per camera: {"clean", "kind", "sensitivity", "zone", "detect"}

A camera with "detect" on is judged by what its pictures show, not by how they changed: a real change is a person
in the zone (or a vehicle or pet that just came), found by a small object detector that runs here (detect.py). For a
camera in the sun, where shadows and light change the picture all day (the gate).
    <prefix>$snapshot/<Room>/<Accessory>/settings/set     (payload: JSON, the settings to change), then
    <prefix>$snapshot/<Room>/<Accessory>/settings         {"ok", "settings"}

The camera's Motion Detected on MQTT is the clean alert, never the sensor's own (on_values): whoever reads the
house (Jarvis, automations, the event log) gets clean alerts like any other event and has nothing else to look up.
The "raw" list in the alerts file is only this module's own note, for tuning the cleaning; nothing should read it.
("clean": false gives a camera's own sensor instead: on by default, there for a camera that takes no pictures.)

A day that fills up (`per_day`) makes room by dropping its pictures of motion that showed nothing (_make_room), so
a noisy night never leaves a camera without pictures, and so without alerts, for the rest of the day.

The pictures of motion that showed no real change go after `quiet_hours` (drop_quiet; cameras whose alerts are
cleaned). The whole folder never grows past `max_mb`: the oldest pictures go first. Files are 640 and folders 750; make
`dir` setgid with the group that may look (the service's own state folder holds nothing else worth reading).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shutil
import time
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .camscore import RUN_GAP, SHOT, SMALL, Scores, threshold
from .layout import Accessory
from .live import frames

log = logging.getLogger("homekit_mqtt.snapshots")

CAMERA_STREAM = "110"      # Camera RTP Stream Management: what makes an accessory a camera
MOTION, BELL = "22", "73"  # Motion Detected, Programmable Switch Event
PRUNE_EVERY = 3600.0
RING_WINDOW, RING_MIN, QUIET = 65.0, 10.0, 3
EXTRA_AFTER = 0.5        # seconds: a Ring run takes one more picture this soon after its first full-size one (0 = not)
LINGER_EVERY = 2.0       # seconds between a Ring run's pictures once it is calm and only goes on because the sensor
                         # still says movement (mostly street traffic); the calm ones of a run with nothing real
                         # yet are not kept (about 290 sensor alerts a day at the gate: 15 pictures each was too many)
CALM_SHARE = 0.5         # a run's picture counts as calm below this share of the real-change score only: a near miss
                         # (someone just stepping into the zone, 2.4 of 3) keeps the run going for the next picture
WATCH = 300.0            # seconds: a Ring run that ends calm, but with something new still in view (a car that
                         # parked, its driver not out yet), is watched this long more: a picture every `every` s,
                         # the alert off; real movement in one, or the camera's own sensor, starts the alert again
WATCH_EVERY = 6.0        # …a picture this often at most while watching (an idle Ring camera's still changes every 20-30 s)
WATCH_KEEP = 30.0        # …of the calm pictures while watching only one this often is kept (the rest showed nothing)
BUFFER = 8.7             # seconds: while a Ring camera's stream runs, Scrypted answers with the oldest whole picture of
                         # the 10 s it keeps, not the newest (measured at the gate: 7.7 to 9.4 s old). Pictures go by
                         # when they were seen, not by when they were asked for (_seen)
DEAF = 75.0              # seconds from a Ring camera's sensor going off until it can go off again (66 at least, of 1,700)
STILL_EVERY = 5.0        # …once its run is over, a still is asked for this often until then: no live stream needed (its
                         # bell answers one press only while one is open), but a new one comes only every 10 s or so
LIVE_QUIET = 60.0        # seconds without a real change after which a live run ends (its video closed, its sensor back)
LIVE_MOST = 600.0        # …and the longest one, whatever changes (sun and shadows; Ring itself ends a video at about 12 min)
LIVE_CALM = 10.0         # …seconds without a real change after which its clean alert ends (the looking goes on)
LIVE_KEEP = 15.0         # …of its calm pictures only one this often is kept (less than RUN_GAP: one run for drop_quiet)
BELL_AFTER = 16.0        # seconds: after a ring, a picture every `every` s this long (whoever rang walks into view;
                         # the one taken as it rings often shows the scene from a moment before, without them)
SETTINGS = {"clean": True, "kind": "apple", "sensitivity": 5, "zone": [], "detect": False}
GONE = ("min_seconds",)  # settings of before: taken (and dropped) without a word
ROOM_EVERY, ROOM_AFTER = 300.0, 120.0   # a full day: look for quiet pictures to drop this often, those older than this


@dataclass
class SnapshotConfig:
    enabled: bool = False
    dir: str = ""              # default: <state>/snapshots
    per_day: int = 4000        # saved pictures per camera per day, at most
    days: int = 7              # how long they're kept
    max_mb: int = 3000         # the whole folder, at most
    min_gap: float = 3.0       # seconds between the first pictures of two alerts of one camera (movement that flickers)
    every: float = 2.0         # while the movement goes on, another picture this often; 0 = only the first
                               # (a camera that takes longer than this to answer just gives fewer)
    burst: float = 120.0       # …for this long at most (movement that never ends, a camera that never says it ended)
    quiet_hours: float = 24.0  # the pictures of a motion alert that showed no real change go after this long
                               # (cameras whose alerts are cleaned; 0 = they stay as long as the others)
    width: int = 1280
    height: int = 720
    live: dict = field(default_factory=dict)   # Ring camera (Room/Accessory) → the RTSP address of its live stream


def _width(path: str) -> int:
    """A saved picture's width (0 when it can't be read)."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size[0]
    except Exception:
        return 0


def _day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t))


def camera_aids(listing: list[dict]) -> set[int]:
    """The accessories of a raw HAP listing that are cameras (the parsed layout drops services with nothing to publish)."""
    def short(u) -> str:
        return str(u or "").upper().split("-")[0].lstrip("0")
    return {a.get("aid") for a in listing or [] if any(short(s.get("type")) == CAMERA_STREAM for s in a.get("services") or [])}


class Snapshots:
    def __init__(self, cfg: SnapshotConfig, root: str, prefix: str,
                 take: Callable[[str, int, int, int], Awaitable[bytes]],
                 publish: Callable[[str, str | None, bool], None]) -> None:
        self.cfg, self.root, self.prefix, self.take, self.publish = cfg, root, prefix, take, publish
        self.aids: dict[str, set[int]] = {}                  # link id → its camera accessories (set_cameras)
        self.cameras: dict[str, tuple[str, int]] = {}        # Room/Accessory → (link id, aid)
        self.by_aid: dict[tuple[str, int], str] = {}
        self.triggers: dict[tuple[str, int, int], str] = {}  # (link id, aid, iid) → "motion" / "bell"
        self.last: dict[str, float] = {}                     # camera → when its last picture was saved
        self.counts: dict[tuple[str, str], int] = {}         # (camera, day) → saved that day
        self.busy: set[str] = set()
        self.room_at: dict[str, float] = {}                  # camera → when room was last made in its full day
        self.same: dict[str, int] = {}                       # camera → its last saved picture (a hash): a repeat isn't kept
        self.moving: dict[str, object] = {}                  # camera → the run of pictures of its movement now (a token)
        self.last_score: dict[str, float] = {}               # camera → the change score of its last judged picture
        self.bell_until: dict[str, float] = {}               # camera → its bell rang: pictures are "-bell" until then
        self.streaming: dict[str, tuple[float, float]] = {}  # Ring camera → its stream's (first, last) full-size picture
        self.sensed: dict[str, float] = {}                   # camera → when its own sensor last went off
        self.closed: dict[str, float] = {}                   # camera → when its live run ended (until its sensor's next word)
        self.poke: dict[str, asyncio.Event] = {}              # camera → set when its sensor says movement during a run
        self.motion_out: Callable[[str, int, int, object], None] | None = None   # a camera's Motion Detected, to publish
        self.motion_key: dict[str, tuple[str, int, int]] = {}                     # camera → its Motion Detected
        self.raw: dict[str, bool] = {}                       # camera → what its own sensor says now
        self.raw_since: dict[str, float] = {}                # camera → when its raw alert of now started
        self.clean_since: dict[str, float] = {}              # camera → when its clean alert of now started
        self.alerts: dict[tuple[str, str], dict] = {}        # (camera, day) → {"raw": [...], "clean": [...]}
        self.all_settings: dict[str, dict] = self._load_settings()
        self.scores = Scores(root, self.settings)
        self.total: int | None = None                        # bytes in the folder (None: not measured yet)
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ what the accessories say
    def set_cameras(self, link_id: str, listing: list[dict]) -> None:
        self.aids[link_id] = camera_aids(listing)

    def listing(self, listed: dict[str, list[Accessory]]) -> None:
        cameras, triggers, motion = {}, {}, {}
        for link_id, accessories in listed.items():
            for a in accessories:
                if a.aid not in self.aids.get(link_id, ()):
                    continue
                cameras[a.path] = (link_id, a.aid)
                for c in a.chars:
                    if c.short in (MOTION, BELL):
                        triggers[(link_id, c.aid, c.iid)] = "motion" if c.short == MOTION else "bell"
                        if c.short == MOTION:
                            motion.setdefault(a.path, (link_id, c.aid, c.iid))
        for camera in set(cameras) - set(self.cameras):     # a folder each, so a reader knows the cameras by name
            try:
                os.makedirs(self._folder(camera), mode=0o750, exist_ok=True)
            except OSError:
                pass
        self.cameras, self.triggers, self.motion_key = cameras, triggers, motion
        self.by_aid = {v: k for k, v in cameras.items()}

    def on_values(self, link_id: str, values: dict[tuple[int, int], object], live: bool) -> dict:
        """What the accessories say. Returns what to publish: the same, but for a camera whose alerts are
        cleaned, its clean alert in place of its sensor's own."""
        out = values
        for (aid, iid), value in values.items():
            reason = self.triggers.get((link_id, aid, iid))
            camera = self.by_aid.get((link_id, aid))
            if reason is None or value is None or not camera:
                continue
            if reason == "bell":
                if live:                                # a ring is part of the run of pictures: it joins the one
                    self.bell_until[camera] = time.time() + BELL_AFTER      # going on (a picture at once), or
                    if camera in self.poke:                                 # starts one
                        self.poke[camera].set()
                    else:
                        self.moving[camera] = token = object()
                        self._spawn(self._run(camera, token))
                continue
            if self.settings(camera)["clean"]:
                if out is values:
                    out = dict(values)
                out[(aid, iid)] = camera in self.clean_since
            on = bool(value)
            self.raw[camera] = on
            if not live:
                continue
            now = time.time()
            if on and camera not in self.raw_since:
                self.raw_since[camera] = now
                self._alert(camera, "raw", now, None)
                self.sensed[camera] = now
                if camera in self.closed:               # (how soon a Ring's sensor is back after its video closed)
                    log.info("%s: its sensor went off %d s after its video was closed", camera, now - self.closed.pop(camera))
            elif not on and camera in self.raw_since:
                start = self.raw_since.pop(camera)
                self._alert(camera, "raw", start, max(0, round(now - start)))
            if not on:
                if self.settings(camera)["kind"] != "ring":
                    self.moving.pop(camera, None)       # movement ended: so does its run of pictures
            elif camera not in self.moving:             # (said again while it goes on: the same run)
                self.moving[camera] = token = object()
                self._spawn(self._run(camera, token))
            elif camera in self.poke:                   # …a run that is only watching goes back to work at once
                self.poke[camera].set()
        return out

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, camera: str, token: object) -> None:
        """A movement (or a bell): the run of pictures from the live stream when there is one, else (or when the
        stream gives nothing) from the camera's stills."""
        if camera in self.cfg.live and self.settings(camera)["kind"] == "ring" and await self._live(camera, token):
            return
        await self._motion(camera, token)
        if self.settings(camera)["kind"] == "ring" and camera not in self.moving and \
                time.time() < self.sensed.get(camera, 0) + DEAF:
            await self._stills(camera, token)

    async def _stills(self, camera: str, token: object) -> None:
        """A Ring camera's sensor is deaf for a while after its run: its stills are judged meanwhile. Its sensor or
        its bell after all: a run again, at once."""
        self.moving[camera], poke, last_real, every, kept = token, asyncio.Event(), None, STILL_EVERY, 0.0
        self.poke[camera] = poke
        try:
            while time.time() < self.sensed.get(camera, 0) + DEAF and not poke.is_set():
                try:
                    await asyncio.wait_for(poke.wait(), every)
                    break
                except asyncio.TimeoutError:
                    pass
                path = await self.save(camera, "motion", gap=False, still=True)      # (None: the same still as before)
                at = self._time_of(path)
                real = await self._real(camera, path) if path else None
                every = self.cfg.every or STILL_EVERY
                if not path or _width(path) <= SMALL:
                    every = STILL_EVERY         # (full-size: its stream still runs, and has a new one every 2 s)
                if real:
                    last_real = at
                    self._clean(camera, True, at)
                elif last_real and at - last_real >= 2 * STILL_EVERY:
                    self._clean(camera, False, last_real + self.cfg.every)
                if path and (real or at - kept >= LIVE_KEEP or (last_real and at - last_real < LIVE_CALM)
                             or self.last_score.pop(camera, 0.0) >= 1):
                    kept = at
                elif path and real is False:
                    self._drop(camera, path)
        finally:
            if self.poke.get(camera) is poke:
                del self.poke[camera]
            if self.moving.get(camera) is token:
                del self.moving[camera]
            self._clean(camera, False, last_real + self.cfg.every if last_real else time.time())
        if poke.is_set() and camera not in self.moving:
            self.moving[camera] = token = object()
            self._spawn(self._run(camera, token))

    async def _live(self, camera: str, token: object) -> bool:
        """A Ring camera's run from its live stream: every picture is judged, a real change makes the clean alert,
        and LIVE_QUIET seconds after the last one (LIVE_MOST after the start at most) the stream is closed. A
        stream that ends by itself before that is opened again. False: it gave no picture at all."""
        start = quiet = time.monotonic()                # quiet: since when nothing has really changed
        last_real, kept, n, reals = None, 0.0, 0, 0
        poke = self.poke[camera] = asyncio.Event()      # (a bell only has to push the end back: we are looking)

        def over() -> bool:
            now = time.monotonic()
            return now - start >= LIVE_MOST or (now - quiet >= LIVE_QUIET and time.time() >= self.bell_until.get(camera, 0))
        try:
            more = True
            while more and not over():
                more = False
                async with aclosing(frames(self.cfg.live[camera])) as pictures:
                    async for data in pictures:
                        more, at, n = True, time.time(), n + 1
                        path = await self.save(camera, "bell" if at < self.bell_until.get(camera, 0) else "motion", False, data)
                        real = await self._real(camera, path) if path else None
                        if real:
                            quiet, last_real, reals = time.monotonic(), at, reals + 1
                            self._clean(camera, True, at)
                        elif last_real and at - last_real >= LIVE_CALM:
                            self._clean(camera, False, last_real + self.cfg.every)
                        if path and (real or at - kept >= LIVE_KEEP or (last_real and at - last_real < LIVE_CALM)):
                            kept = at
                        elif path and real is False and path.endswith("-motion.jpg"):
                            self._drop(camera, path)
                        if over():
                            break
            if n:
                log.info("%s: looked at its video for %d s: %d pictures, %d with a real change",
                         camera, time.monotonic() - start, n, reals)
                self.closed[camera] = time.time()
            return bool(n)
        finally:
            if self.poke.get(camera) is poke:
                del self.poke[camera]
            self._clean(camera, False, last_real + self.cfg.every if last_real else time.time())
            if n and self.moving.get(camera) is token:
                del self.moving[camera]

    async def _motion(self, camera: str, token: object) -> None:
        """The run of pictures of one movement: one as it starts, one `every` seconds later, then one every
        `every` seconds until it ends (or `burst` is up) — for a Ring camera until the scene is quiet again
        (or RING_WINDOW is up), whatever its sensor says. The pictures' verdicts make the clean alert.

        A Ring camera's run that saw real movement and ends with the scene still unlike the settled one (a car
        that parked) goes on watching: the alert ends, a picture every `every` seconds for WATCH seconds, and
        whichever comes first, a picture with real movement or the camera's own sensor, makes it a run again at
        once (the alert back on with the picture). It stops when the scene is back as it was, or WATCH is up.
        Only live (full-size) pictures are judged while watching: once the live stream has ended, the camera's
        small cloud still is frozen and then jumps, so then its own sensor is what tells."""
        loop, st = asyncio.get_running_loop(), self.settings(camera)
        ring, every = st["kind"] == "ring", self.cfg.every
        limit = RING_WINDOW if ring else self.cfg.burst
        start, k, calm, last_real, extra = loop.time(), 0, 0, None, False
        seen_real, last_path, watching, watch_until, back, kept = False, None, False, 0.0, 0, 0.0
        last_w = 0                                      # the width of the last judged picture (Ring)
        linger = False                                  # calm, going on only for the sensor's sake
        belled = lambda: time.time() < self.bell_until.get(camera, 0)     # its bell rang a moment ago
        why = lambda: "bell" if belled() else "motion"
        poke = self.poke[camera] = asyncio.Event()
        try:
            while True:
                if watching:
                    try:
                        await asyncio.wait_for(poke.wait(), max(every, WATCH_EVERY))
                    except asyncio.TimeoutError:
                        pass
                    poked = poke.is_set()
                    poke.clear()
                    path = await self.save(camera, why(), gap=False)
                    at = self._time_of(path)
                    real = await self._real(camera, path) if path else None
                    w = _width(path) if path else 0
                    if w and (w <= SMALL or (last_w and w != last_w)):
                        real = None     # a Ring camera's small cloud still (its live stream has ended): it is
                                        # frozen for 20-30 s and then jumps, light and leaf shadows and all, so
                                        # it tells nothing about movement; only its own sensor does then
                    last_w = w or last_w
                    if real or poked:           # movement: a run again, from now
                        watching, start, k, calm, seen_real = False, loop.time(), 1, 0, bool(real)
                        if real:
                            last_real = at
                            self._clean(camera, True, at)
                        log.info("%s: movement while watching (%s): a run again", camera, "picture" if real else "sensor")
                        continue
                    if path and real is not None:
                        differs = await asyncio.to_thread(self.scores.differs, camera, path, at)
                        back = back + 1 if differs is False else 0
                        if at - kept < WATCH_KEEP and back < 2 and path.endswith("-motion.jpg"):
                            self._drop(camera, path)        # calm, and one was kept not long ago
                        else:
                            kept = at
                    if back >= 2 or loop.time() > watch_until:
                        break
                    continue
                if k:
                    try:                                # (the bell, or the sensor again: a picture at once)
                        await asyncio.wait_for(poke.wait(), max(0.0, start + k * every - loop.time()))
                    except asyncio.TimeoutError:
                        pass
                    poke.clear()
                    mine = self.moving.get(camera) is token
                    # an Apple camera's run ends with its sensor's movement (the second picture is always taken: a
                    # camera may say "ended" after 2 s while someone is still walking up), a ring's a while after it
                    if not ring and k > 1 and ((not mine and (camera in self.moving or not belled()))
                                               or (mine and not belled() and not self.raw.get(camera))):
                        break
                first = await self.save(camera, why(), gap=not k and not belled())
                for _ in range(5 if not k and belled() else 0):     # a ring always gets its picture: not taken only
                    if first or camera not in self.busy:            # because another was being fetched just then
                        break
                    await asyncio.sleep(0.4)
                    first = await self.save(camera, why(), gap=False)
                shots = [(self._time_of(first), first)]
                if ring and EXTRA_AFTER and not extra and shots[0][1] and _width(shots[0][1]) > SMALL:
                    extra = True            # the first full-size picture of a Ring run often comes out half broken
                    await asyncio.sleep(EXTRA_AFTER)                    # (an incomplete first frame of the stream):
                    another = await self.save(camera, why(), gap=False)
                    shots.append((self._time_of(another), another))     # another, right after
                for at, path in shots:
                    real = await self._real(camera, path) if path else None
                    if ring and real is not None and last_w > SMALL and 0 < _width(path) <= SMALL:
                        real = None     # the live stream ended mid-run: the small still is no verdict either way
                    if real:
                        calm, last_real, seen_real = 0, at, True
                        self._clean(camera, True, at)
                    elif real is not None:      # (None: not judged, e.g. a broken picture: neither change nor calm)
                        near = self.last_score.pop(camera, 0.0) >= CALM_SHARE * threshold(st.get("sensitivity", 5))
                        calm = 0 if near else calm + 1
                    if real is not None:
                        last_path, last_w = (path, at), _width(path) if ring else 0
                        if linger and not real and calm and not seen_real and path.endswith("-motion.jpg"):
                            self._drop(camera, path)    # lingering for the sensor, and nothing to see
                if every <= 0:
                    break
                elapsed = loop.time() - start
                k = max(k + 1, int(elapsed / every) + 1)    # a slow camera: skip, don't bunch up
                # (a Ring run goes on while its own sensor still says movement: it is on for 30 s and then deaf for
                # about a minute, so ending sooner left that whole stretch unseen, e.g. a garage door opening)
                over = ring and calm >= QUIET and elapsed >= RING_MIN and not belled()
                linger = over and bool(self.raw.get(camera))
                if linger and LINGER_EVERY > every:
                    k += round(LINGER_EVERY / every) - 1
                if (over and not self.raw.get(camera)) or k * every > limit:
                    if ring and WATCH > 0 and seen_real and last_path and \
                            await asyncio.to_thread(self.scores.differs, camera, *last_path):
                        watch_until = loop.time() + WATCH
                        log.info("%s: calm, but something new is still in view: watching", camera)
                    elif loop.time() >= watch_until:
                        break                   # (else: the sensor's run while watching showed nothing: the
                    self._clean(camera, False, last_real + every if last_real else time.time())   # watch goes on)
                    watching, back, kept = True, 0, time.time()
                    poke.clear()
                    continue
        finally:
            if self.poke.get(camera) is poke:
                del self.poke[camera]
            if self.moving.get(camera) is token:        # the run is over: movement said again starts a new one
                del self.moving[camera]
            self._clean(camera, False, last_real + every if ring and last_real else time.time())

    def _seen(self, camera: str, data: bytes, now: float) -> float:
        """When a Ring camera saw the picture it gave when asked at `now`: see BUFFER. As its stream starts there is
        nothing that old yet, so none is older than the stream's first."""
        if self.settings(camera)["kind"] != "ring":
            return now
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as im:
                full = im.size[0] > SMALL
        except Exception:
            return now
        if not full:
            self.streaming.pop(camera, None)
            return now
        first, last = self.streaming.get(camera, (now, now))
        if now - last > RUN_GAP:
            first = now
        self.streaming[camera] = first, now
        return max(first, now - BUFFER)

    @staticmethod
    def _time_of(path: str | None) -> float:
        """When a saved picture was seen (now, when there is none)."""
        try:
            day, name = path.split(os.sep)[-2:]
            return time.mktime(time.strptime(day + name[:6], "%Y-%m-%d%H%M%S"))
        except (AttributeError, ValueError):
            return time.time()

    def _drop(self, camera: str, path: str) -> None:
        """A picture that showed nothing while watching: gone at once (its score stays noted)."""
        try:
            size = os.path.getsize(path)
            os.remove(path)
        except OSError:
            return
        day = os.path.basename(os.path.dirname(path))
        if self.counts.get((camera, day)):
            self.counts[(camera, day)] -= 1
        if self.total is not None:
            self.total -= size

    async def _real(self, camera: str, path: str) -> bool | None:
        """Does the picture show a real change? None: it wasn't judged (broken, not a picture, nothing before it)."""
        try:
            await asyncio.to_thread(self.scores.update, camera)
            day, name = path.split(os.sep)[-2:]
            score, real, judged = self.scores.verdict(camera, day, name)
            if score is not None:
                self.last_score[camera] = score
            return real if judged else None
        except Exception:
            log.exception("%s: scoring failed", camera)
            return False

    def _clean(self, camera: str, on: bool, t: float) -> None:
        """The camera's clean alert starts or ends: noted, and published when its alerts are cleaned."""
        if on == (camera in self.clean_since):
            return
        if on:
            self.clean_since[camera] = t
            self._alert(camera, "clean", t, None)
        else:
            start = self.clean_since.pop(camera)
            self._alert(camera, "clean", start, max(0, round(t - start)))
        self._say(camera)

    def _say(self, camera: str) -> None:
        key = self.motion_key.get(camera)
        if key and self.motion_out:
            clean = self.settings(camera)["clean"]
            self.motion_out(*key, camera in self.clean_since if clean else self.raw.get(camera, False))

    # ------------------------------------------------------------------ alerts and settings
    def _alert_file(self, camera: str, day: str) -> str:
        return os.path.join(self._folder(camera), day + ".alerts.json")

    def _alert(self, camera: str, kind: str, start: float, seconds: int | None) -> None:
        day, key = _day(start), (camera, _day(start))
        if key not in self.alerts:
            for old in [k for k in self.alerts if k[1] != day]:
                del self.alerts[old]
            try:
                with open(self._alert_file(camera, day)) as f:
                    self.alerts[key] = json.load(f)
            except (OSError, ValueError):
                self.alerts[key] = {}
        rows = self.alerts[key].setdefault(kind, [])
        if seconds is not None and rows and rows[-1] == [int(start), None]:
            rows[-1][1] = seconds
        else:
            rows.append([int(start), seconds])
        try:
            self._write(self._alert_file(camera, day), json.dumps(self.alerts[key], separators=(",", ":")).encode())
        except OSError as e:
            log.warning("%s: couldn't note the alert (%s)", camera, e)

    def _load_settings(self) -> dict:
        try:
            with open(os.path.join(self.root, "settings.json")) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def settings(self, camera: str) -> dict:
        return {**SETTINGS, **{k: v for k, v in (self.all_settings.get(camera) or {}).items() if k in SETTINGS}}

    def set_settings(self, camera: str, new: dict) -> dict:
        """Change some of a camera's settings (ValueError: one isn't right). Another zone or sensitivity: its
        pictures are scored again."""
        st = self.settings(camera)
        if not isinstance(new, dict) or set(new) - set(SETTINGS) - set(GONE):
            raise ValueError("settings: " + ", ".join(SETTINGS))
        if "clean" in new:
            st["clean"] = bool(new["clean"])
        if "detect" in new:
            st["detect"] = bool(new["detect"])
        if "kind" in new:
            if new["kind"] not in ("ring", "apple"):
                raise ValueError("kind: ring or apple")
            st["kind"] = new["kind"]
        for k, lo, hi in (("sensitivity", 1, 10),):
            if k in new:
                v = float(new[k])
                if not lo <= v <= hi:
                    raise ValueError(f"{k}: {lo} to {hi}")
                st[k] = v
        if "zone" in new:
            zone = [[round(float(x), 4), round(float(y), 4)] for x, y in new["zone"] or []]
            if len(zone) > 40 or any(not (0 <= v <= 1) for p in zone for v in p) or len(zone) in (1, 2):
                raise ValueError("zone: 3 to 40 corners, each [x, y] from 0 to 1 (or none)")
            st["zone"] = zone
        old = self.settings(camera)
        self.all_settings[camera] = st
        self._write(os.path.join(self.root, "settings.json"), json.dumps(self.all_settings, indent=1).encode())
        if (old["zone"], old["sensitivity"]) != (st["zone"], st["sensitivity"]):     # ("detect": from the next picture on)
            self.scores.reset(camera)
        if old["clean"] != st["clean"]:
            self._say(camera)
        return st

    # ------------------------------------------------------------------ taking and keeping
    def _folder(self, camera: str) -> str:
        return os.path.join(self.root, *camera.split("/"))

    def _count(self, camera: str, day: str) -> int:
        key = (camera, day)
        if key not in self.counts:
            for old in [k for k in self.counts if k[1] != day]:
                del self.counts[old]
            try:
                self.counts[key] = sum(1 for n in os.listdir(os.path.join(self._folder(camera), day)) if n.endswith(".jpg"))
            except OSError:
                self.counts[key] = 0
        return self.counts[key]

    def _write(self, path: str, data: bytes) -> None:
        os.makedirs(os.path.dirname(path), mode=0o750, exist_ok=True)
        fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(path + ".new", path)

    async def _grab(self, camera: str) -> bytes:
        link_id, aid = self.cameras[camera]
        data = await self.take(link_id, aid, self.cfg.width, self.cfg.height)
        if not data or data[:2] != b"\xff\xd8":
            raise ValueError("the camera sent no picture")
        return data

    async def save(self, camera: str, reason: str, gap: bool = True, data: bytes | None = None,
                   still: bool = False) -> str | None:
        """A picture for the record (`data`: this one, else the camera is asked for one; `still`: a small one is
        judged against the small ones). None when it isn't taken: too soon after the last, the day is full, one is
        already being taken, or the camera didn't give one."""
        now = time.time()
        day = _day(now)
        if camera not in self.cameras or camera in self.busy:
            return None
        if gap and now - self.last.get(camera, 0) < self.cfg.min_gap:
            return None
        if self._count(camera, day) >= self.cfg.per_day and not await self._make_room(camera, now):
            return None
        self.busy.add(camera)
        try:
            seen = now
            if not data:
                data = await self._grab(camera)
                seen = self._seen(camera, data, now)
            shot_day = _day(seen)
            mark = hash(bytes(data))                                # (a camera answers with a bytearray)
            if not gap and self.same.get(camera) == mark:           # within a run: the camera sent the very same
                return None                                         # picture again (it hadn't a newer one yet)
            self.same[camera] = mark
            for later in range(5):          # names go by the second: two pictures within one never overwrite
                name = time.strftime("%H%M%S", time.localtime(seen + later)) + f"-{reason}.jpg"
                path = os.path.join(self._folder(camera), shot_day, name)
                if not os.path.exists(path):
                    break
            if still:
                self.scores.aside.add((camera, shot_day, name))
            await asyncio.to_thread(self._write, path, data)
        except Exception as e:      # a camera that's off, a full disk: never the bridge's problem
            log.warning("%s: no picture (%s)", camera, str(e) or type(e).__name__)
            return None
        finally:
            self.busy.discard(camera)
        self.last[camera] = now
        self.counts[(camera, shot_day)] = self._count(camera, shot_day) + 1
        if self.total is not None:
            self.total += len(data)
            if self.total > self.cfg.max_mb * 1_000_000:
                await asyncio.to_thread(self.prune)
        rel = os.path.relpath(path, self.root)
        self.publish(f"{self.prefix}$snapshot/{camera}", json.dumps({"ok": True, "file": rel, "time": int(seen), "reason": reason}), False)
        return path

    async def command(self, topic: str, payload: str) -> bool:
        """<prefix>$snapshot/<Room>/<Accessory>/set: a picture now, kept as latest.jpg. True when the topic was ours."""
        head = self.prefix + "$snapshot/"
        if not topic.startswith(head) or not topic.endswith("/set"):
            return False
        if topic.endswith("/settings/set"):
            camera = topic[len(head):-len("/settings/set")]
            try:
                if camera not in self.cameras:
                    raise ValueError("no such camera")
                answer = {"ok": True, "settings": self.set_settings(camera, json.loads(payload))}      # (here, not in a thread: one at a time)
                log.info("%s: settings %s", camera, {k: v for k, v in answer["settings"].items() if k != "zone"})
            except (ValueError, TypeError, OSError) as e:
                answer = {"ok": False, "error": str(e) or type(e).__name__}
            self.publish(f"{head}{camera}/settings", json.dumps(answer), False)
            return True
        camera = topic[len(head):-len("/set")]
        answer = {"ok": False, "id": payload[:64], "reason": "request"}
        if camera not in self.cameras:
            answer["error"] = "no such camera"
        else:
            try:
                data = await self._grab(camera)
                now = self._seen(camera, data, time.time())     # kept with the day's pictures too (beyond per_day), so it can be shown later
                path = os.path.join(self._folder(camera), _day(now), time.strftime("%H%M%S", time.localtime(now)) + "-request.jpg")
                await asyncio.to_thread(self._write, path, data)
                await asyncio.to_thread(self._write, os.path.join(self._folder(camera), "latest.jpg"), data)
                if self.total is not None:
                    self.total += 2 * len(data)
                answer.update(ok=True, file=os.path.relpath(path, self.root), time=int(now))
            except Exception as e:
                answer["error"] = str(e) or type(e).__name__
        if not answer["ok"]:
            log.warning("%s: no picture on request (%s)", camera, answer["error"])
        self.publish(f"{self.prefix}$snapshot/{camera}", json.dumps(answer), False)
        return True

    # ------------------------------------------------------------------ tidying
    def prune(self) -> None:
        """Drop days older than `days`, then the oldest pictures until the folder fits in `max_mb`."""
        oldest = _day(time.time() - (self.cfg.days - 1) * 86400)
        files: list[tuple[str, str, int]] = []        # (day + name, path, size): sorts oldest first
        total = 0
        for folder, dirs, names in os.walk(self.root):
            day = os.path.basename(folder)
            if len(day) == 10 and day[4] == "-" and day[7] == "-":
                dirs[:] = []
                if day < oldest:
                    shutil.rmtree(folder, ignore_errors=True)
                    continue
                for n in names:
                    try:
                        size = os.path.getsize(os.path.join(folder, n))
                    except OSError:
                        continue
                    files.append((f"{day}/{n}", os.path.join(folder, n), size))
                    total += size
            else:
                for n in names:
                    if n.endswith(".alerts.json") and n[:10] < oldest and len(n) == 22:
                        try:
                            os.remove(os.path.join(folder, n))
                        except OSError:
                            pass
                        continue
                    try:
                        total += os.path.getsize(os.path.join(folder, n))
                    except OSError:
                        pass
        limit = self.cfg.max_mb * 1_000_000 * 0.95      # some room, so it isn't done again on the next picture
        if total > self.cfg.max_mb * 1_000_000:
            files.sort()
            for _, path, size in files:
                if total <= limit:
                    break
                try:
                    os.remove(path)
                    total -= size
                except OSError:
                    pass
            self.counts.clear()
            log.info("pictures: over %d MB, dropped the oldest", self.cfg.max_mb)
        self.total = total

    async def _make_room(self, camera: str, now: float) -> bool:
        """The camera's day is full: drop its pictures of motion that showed nothing (the ones a couple of minutes
        old already). True when there is room again."""
        if not self.settings(camera)["clean"] or now - self.room_at.get(camera, 0) < ROOM_EVERY:
            return False
        self.room_at[camera] = now
        await asyncio.to_thread(self.drop_quiet, now, ROOM_AFTER / 3600, camera)
        return self._count(camera, _day(now)) < self.cfg.per_day

    def drop_quiet(self, now: float | None = None, hours: float | None = None, only: str | None = None) -> int:
        """Delete the pictures of motion that showed nothing (`quiet_hours` after it): of each camera whose alerts
        are cleaned, a run of motion pictures (RUN_GAP apart at most) in which every picture has been judged,
        none shows a real change, at least 2 were really compared (a broken picture or the first of all is not, so
a run whose only full-size picture was broken stays). A clean alert always has a picture with a real change,
        so a run without one is quiet whatever the alert notes say (notes from before that rule would keep a noisy
        night's pictures, and a full day). Bell pictures and the ones asked for stay, and so do the alert notes.
        How many went."""
        hours = self.cfg.quiet_hours if hours is None else hours
        if hours <= 0:
            return 0
        now, gone = now or time.time(), 0
        before = now - hours * 3600
        for camera in [only] if only else list(self.cameras):
            if not self.settings(camera)["clean"]:
                continue
            folder = self._folder(camera)
            try:
                days = sorted(d for d in os.listdir(folder) if len(d) == 10 and d[4] == "-" and d <= _day(before))
            except OSError:
                continue
            for day in days:
                try:
                    names = sorted(n for n in os.listdir(os.path.join(folder, day)) if (m := SHOT.match(n)) and m[4] == "motion")
                    with open(self._alert_file(camera, day)) as f:
                        json.load(f)
                except (OSError, ValueError, TypeError, AttributeError):
                    continue        # (no alert notes that day: nothing is known to be quiet)
                scored, run = self.scores.known(camera, day), []
                at = lambda n: time.mktime(time.strptime(day + n[:6], "%Y-%m-%d%H%M%S"))
                for n in names + [None]:
                    if run and (n is None or at(n) - at(run[-1]) > RUN_GAP):
                        last = at(run[-1])
                        judged = sum(1 for x in run if x in scored and scored[x][0] is not None)
                        if last < before and judged >= 2 and all(x in scored and not scored[x][1] for x in run):
                            for x in run:
                                try:
                                    os.remove(os.path.join(folder, day, x))
                                    gone += 1
                                except OSError:
                                    pass
                        run = []
                    if n is not None:
                        run.append(n)
        if gone:
            self.counts.clear()
            log.info("pictures: dropped %d of motion that showed no real change", gone)
        return gone

    async def _score(self) -> None:
        """Pictures with no score yet (those from before, or after a zone changed), a few at a time."""
        while True:
            for camera in list(self.cameras):
                try:
                    while await asyncio.to_thread(self.scores.update, camera, 40) == 40:
                        await asyncio.sleep(0.3)
                except Exception:
                    log.exception("%s: scoring failed", camera)
            await asyncio.sleep(10)

    async def run(self) -> None:
        try:
            os.makedirs(self.root, mode=0o750, exist_ok=True)
        except OSError as e:
            log.warning("pictures: can't use %s (%s)", self.root, e)
        self._spawn(self._score())
        while True:
            try:
                await asyncio.to_thread(self.drop_quiet)
                await asyncio.to_thread(self.prune)
            except Exception:
                log.exception("pictures: tidying failed")
            await asyncio.sleep(PRUNE_EVERY)
