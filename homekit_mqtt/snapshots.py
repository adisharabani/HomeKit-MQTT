"""Camera pictures: a still from a HomeKit camera when it sees movement (or its bell is pressed), and on request.

While a camera keeps seeing movement a picture is saved every `every` seconds (for `burst` seconds at most), so
one motion alert is a short run of pictures, a few seconds apart.

A camera is an accessory with a Camera RTP Stream Management service; HAP gives a still of what it sees now
(POST /resource), nothing from the past, so the past is what was saved here:

    <dir>/<Room>/<Accessory>/<YYYY-MM-DD>/<HHMMSS>-<motion|bell>.jpg     kept `days` days, `per_day` a day at most
    <dir>/<Room>/<Accessory>/latest.jpg                                  the last one asked for

    <prefix>$snapshot/<Room>/<Accessory>/set   (payload: any request id)  takes one now (…-request.jpg), then
    <prefix>$snapshot/<Room>/<Accessory>       {"ok", "file", "time", "reason", "id"}   (also after each saved one)

The whole folder never grows past `max_mb`: the oldest pictures go first. Files are 640 and folders 750; make
`dir` setgid with the group that may look (the service's own state folder holds nothing else worth reading).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .layout import Accessory

log = logging.getLogger("homekit_mqtt.snapshots")

CAMERA_STREAM = "110"      # Camera RTP Stream Management: what makes an accessory a camera
MOTION, BELL = "22", "73"  # Motion Detected, Programmable Switch Event
PRUNE_EVERY = 3600.0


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
    width: int = 1280
    height: int = 720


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
        self.same: dict[str, int] = {}                       # camera → its last saved picture (a hash): a repeat isn't kept
        self.moving: dict[str, object] = {}                  # camera → the run of pictures of its movement now (a token)
        self.total: int | None = None                        # bytes in the folder (None: not measured yet)
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ what the accessories say
    def set_cameras(self, link_id: str, listing: list[dict]) -> None:
        self.aids[link_id] = camera_aids(listing)

    def listing(self, listed: dict[str, list[Accessory]]) -> None:
        cameras, triggers = {}, {}
        for link_id, accessories in listed.items():
            for a in accessories:
                if a.aid not in self.aids.get(link_id, ()):
                    continue
                cameras[a.path] = (link_id, a.aid)
                for c in a.chars:
                    if c.short in (MOTION, BELL):
                        triggers[(link_id, c.aid, c.iid)] = "motion" if c.short == MOTION else "bell"
        for camera in set(cameras) - set(self.cameras):     # a folder each, so a reader knows the cameras by name
            try:
                os.makedirs(self._folder(camera), mode=0o750, exist_ok=True)
            except OSError:
                pass
        self.cameras, self.triggers = cameras, triggers
        self.by_aid = {v: k for k, v in cameras.items()}

    def on_values(self, link_id: str, values: dict[tuple[int, int], object], live: bool) -> None:
        if not live:
            return
        for (aid, iid), value in values.items():
            reason = self.triggers.get((link_id, aid, iid))
            camera = self.by_aid.get((link_id, aid))
            if reason is None or value is None or not camera:
                continue
            if reason == "bell":
                self._spawn(self.save(camera, reason))
            elif not value:
                self.moving.pop(camera, None)           # movement ended: so does its run of pictures
            elif camera not in self.moving:             # (said again while it goes on: the same run)
                self.moving[camera] = token = object()
                self._spawn(self._motion(camera, token))

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _motion(self, camera: str, token: object) -> None:
        """A picture as the movement starts, one `every` seconds later, then one every `every` seconds until it ends
        (or `burst` is up)."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            await self.save(camera, "motion")
            n = 1
            while self.cfg.every > 0 and n * self.cfg.every <= self.cfg.burst:
                await asyncio.sleep(max(0.0, start + n * self.cfg.every - loop.time()))
                if n > 1 and self.moving.get(camera) is not token:     # (the second is always taken: a camera may say
                    return                                             # "ended" after 2 s while someone is still walking up)
                await self.save(camera, "motion", gap=False)
                n = max(n + 1, int((loop.time() - start) / self.cfg.every) + 1)   # a slow camera: skip, don't bunch up
        finally:
            if self.moving.get(camera) is token:        # the burst is up: movement said again starts a new run
                del self.moving[camera]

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

    async def save(self, camera: str, reason: str, gap: bool = True) -> str | None:
        """A picture for the record. None when it isn't taken: too soon after the last, the day is full, one is
        already being taken, or the camera didn't give one."""
        now = time.time()
        day = _day(now)
        if camera not in self.cameras or camera in self.busy:
            return None
        if gap and now - self.last.get(camera, 0) < self.cfg.min_gap:
            return None
        if self._count(camera, day) >= self.cfg.per_day:
            return None
        self.busy.add(camera)
        try:
            data = await self._grab(camera)
            mark = hash(bytes(data))                                # (a camera answers with a bytearray)
            if not gap and self.same.get(camera) == mark:           # within a run: the camera sent the very same
                return None                                         # picture again (it hadn't a newer one yet)
            self.same[camera] = mark
            name = time.strftime("%H%M%S", time.localtime(now)) + f"-{reason}.jpg"
            path = os.path.join(self._folder(camera), day, name)
            await asyncio.to_thread(self._write, path, data)
        except Exception as e:      # a camera that's off, a full disk: never the bridge's problem
            log.warning("%s: no picture (%s)", camera, str(e) or type(e).__name__)
            return None
        finally:
            self.busy.discard(camera)
        self.last[camera] = now
        self.counts[(camera, day)] = self._count(camera, day) + 1
        if self.total is not None:
            self.total += len(data)
            if self.total > self.cfg.max_mb * 1_000_000:
                await asyncio.to_thread(self.prune)
        rel = os.path.relpath(path, self.root)
        self.publish(f"{self.prefix}$snapshot/{camera}", json.dumps({"ok": True, "file": rel, "time": int(now), "reason": reason}), False)
        return path

    async def command(self, topic: str, payload: str) -> bool:
        """<prefix>$snapshot/<Room>/<Accessory>/set: a picture now, kept as latest.jpg. True when the topic was ours."""
        head = self.prefix + "$snapshot/"
        if not topic.startswith(head) or not topic.endswith("/set"):
            return False
        camera = topic[len(head):-len("/set")]
        answer = {"ok": False, "id": payload[:64], "reason": "request"}
        if camera not in self.cameras:
            answer["error"] = "no such camera"
        else:
            try:
                data = await self._grab(camera)
                now = time.time()       # kept with the day's pictures too (beyond per_day), so it can be shown later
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

    async def run(self) -> None:
        try:
            os.makedirs(self.root, mode=0o750, exist_ok=True)
        except OSError as e:
            log.warning("pictures: can't use %s (%s)", self.root, e)
        while True:
            try:
                await asyncio.to_thread(self.prune)
            except Exception:
                log.exception("pictures: tidying failed")
            await asyncio.sleep(PRUNE_EVERY)
