"""How much each camera picture differs from the one taken before it (a "change score", 0–100), and whether it
shows a real change.

Both pictures are made small and grey, with slow light and shadow taken out (a high-pass), and compared cell by
cell (20 × 15 cells). A cell counts as changed when it differs clearly more than that cell usually does on this
camera: leaves, clouds and a road flicker in every pair, so each camera's last 40 pairs teach which cells are
restless and by how much. The score is the share of changed cells — of the cells inside the camera's zone, when
it has one (a polygon; nothing outside it is looked at). A score of `real` or more is a real change; `real`
follows the camera's sensitivity (1–10: threshold()).

Within a run of pictures (one alert, a few seconds apart) the verdict is the score itself. The first picture of
a run has nothing recent before it, and the picture before it may still show whoever set off the last alert, so
it is judged against the camera's last settled scene instead: the last picture of an earlier run that ended calm
(its last two pictures alike). So an empty scene after someone walked through is no change, a car that parked
and stayed becomes the new settled scene, and someone standing still from the first picture on is a change. A
settled scene older than STALE (the sun moved, night came) judges nothing: the run's own pictures decide then.

A Ring camera's small stills between two runs (Scores.aside: the caller says which) are judged by a Stills scorer
instead, against other small ones only: next to its full-size pictures their colours and sharpness look like a change.

A broken picture (broken()) is left out: no score, no verdict, and the next one is compared with the one before it.

Scores are worked out once, in the order the pictures were taken, and kept per camera and day:

    <dir>/<Room>/<Accessory>/<YYYY-MM-DD>.scores.json     {"version", "scores": {"<HHMMSS>-<why>.jpg": [score, real]}}

A camera with "detect" on in its settings is not judged by the change score at all: a picture is a real change
when the object detector (detect.py) finds a person in the zone (one it is less sure of counts too when it stands
upright and the change score agrees that the picture changed), or a vehicle or pet that wasn't just there. The
sun moves shadows, lights walls and hides behind clouds, and no comparison of two pictures tells that from someone
walking in; what a picture shows doesn't depend on the light. The change score is still worked out and noted, with
what the comparison would have said, next to what was found:

    … "seen": {"<HHMMSS>-<why>.jpg": [would the change score have called it real, [[what, confidence, x, y, w, h], …]]}

("scores" keeps its two values, so whoever reads it needs to know nothing of this.) No detector (detect.ready()):
the change score judges, as without "detect".

Scores.update() scores what is new; Scores.reset() (the zone or the sensitivity changed) scores a camera again
(what the detector found is kept: only the verdicts are worked out again)."""

from __future__ import annotations

import json
import os
import re
import threading
import time

from . import detect

W, H, CW, CH = 160, 90, 20, 15
FLOOR, TIMES, MEMORY = 10, 2.0, 40     # a cell changed: by FLOOR at least, and TIMES what it usually does (+3)
USUAL = 0.7                            # …"usually": in most of the last pairs (people coming and going for a while are not flicker)
RUN_GAP = 20.0                         # seconds between two pictures from which the later one starts a new run
SMALL = 640                            # a picture this wide at most is a small one (a Ring camera's cloud still)
STILL_GAP = 90.0                       # seconds: a still is compared with the small one before it up to this old
STALE = 1800.0                         # a settled scene older than this judges nothing
VERSION = 4                            # of the way of scoring: another one scores everything again
DETECT_BACK = 600.0                    # seconds: the detector looks at pictures no older than this (scoring a camera
                                       # again must not hold up its alerts for the minutes a week of pictures takes)
BROKEN_ROWS, BROKEN_SAME, BROKEN_ACROSS = 0.025, 1.0, 2.0   # broken(): see there
SHOT = re.compile(r"^(\d\d)(\d\d)(\d\d)(?:\.\d\d)?-(motion|bell|request)\.jpg$")


def stamp(t: float) -> str:
    """The start of a picture's name: when it was seen, HHMMSS and hundredths ("180213.45"). Names sort by time."""
    c = int(t * 100 + 1e-3)         # (a hair more, so a time read back from a name gives that name)
    return time.strftime("%H%M%S", time.localtime(c // 100)) + f".{c % 100:02d}"


def seen_at(day: str, name: str) -> float:
    """When the picture was seen (names from before 1 Jan 2027 are whole seconds). ValueError: not a picture's name."""
    t = time.mktime(time.strptime(day + name[:6], "%Y-%m-%d%H%M%S"))
    return t + int(name[7:9]) / 100 if name[6:7] == "." else t
DAY = re.compile(r"^\d{4}-\d\d-\d\d$")


def threshold(sensitivity: float) -> float:
    """The score from which a picture shows a real change: 3 at sensitivity 5, 12 at 1, about 0.5 at 10."""
    return round(3.0 * 2 ** ((5 - max(1.0, min(10.0, float(sensitivity)))) / 2), 2)


def zone_cells(zone) -> list[bool] | None:
    """Which cells a zone covers ([[x, y], …] corners, 0–1 of the picture): those whose middle is inside it.
    None: no zone (fewer than 3 corners, or it covers nothing)."""
    try:
        pts = [(float(x), float(y)) for x, y in zone or []]
    except (TypeError, ValueError):
        return None
    if len(pts) < 3:
        return None
    out = []
    for r in range(CH):
        for c in range(CW):
            x, y, inside = (c + 0.5) / CW, (r + 0.5) / CH, False
            for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
                if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                    inside = not inside
            out.append(inside)
    return out if any(out) else None


def signature(file: str):
    from PIL import Image, ImageChops, ImageFilter
    with Image.open(file) as im:
        im.draft("L", (W * 2, H * 2))
        g = im.convert("L").resize((W, H), Image.BILINEAR)
    return ImageChops.subtract(g, g.filter(ImageFilter.GaussianBlur(8)), 1, 128)


def broken(file: str) -> bool:
    """A picture whose lower part is vertical streaks: the camera sent an incomplete frame (a Ring camera's first
    full-size one often is) and the decoder stretched the last row it had down to the bottom. Seen as: at least
    BROKEN_ROWS of the height at the bottom where each row is (almost) the one above it (by less than BROKEN_SAME
    on average), while the bottom row itself changes across (BROKEN_ACROSS or more on average; a dark, even floor
    at night does not)."""
    from PIL import Image
    with Image.open(file) as im:
        im.draft("L", (max(1, im.size[0] // 8), max(1, im.size[1] // 8)))
        g = im.convert("L")
    w, h = g.size
    if w < 2 or h < 10:
        return False
    b = g.tobytes()
    rows = [b[y * w:(y + 1) * w] for y in range(h)]
    same = 0
    for y in range(h - 1, 0, -1):
        if sum(abs(p - q) for p, q in zip(rows[y], rows[y - 1])) / w >= BROKEN_SAME:
            break
        same += 1
    if same < max(3, BROKEN_ROWS * h):
        return False
    last = rows[-1]
    return sum(abs(last[x] - last[x + 1]) for x in range(w - 1)) / (w - 1) >= BROKEN_ACROSS


def small(file: str) -> bool:
    from PIL import Image
    try:
        with Image.open(file) as im:
            return im.size[0] <= SMALL
    except Exception:
        return False


def cells(a, b) -> bytes:
    from PIL import Image, ImageChops
    return ImageChops.difference(a, b).resize((CW, CH), Image.BOX).tobytes()


class Scorer:
    """One camera's pictures, in order."""

    def __init__(self, real: float = 3.0, zone: list[bool] | None = None) -> None:
        self.real, self.zone = real, zone
        self.prev = None
        self.prev_t = 0.0
        self.calm = False                # the picture before this one was like the one before it (or like the settled scene)
        self.ref = None                  # the settled scene
        self.ref_t = 0.0
        self.seen: list[bytes] = []      # the last pairs' cells: what each cell usually does
        self.skipped = False             # the last picture given was left out (broken, or not a picture)

    def _share(self, c: bytes) -> float:
        if len(self.seen) >= 6:
            k = int(len(self.seen) * USUAL)
            usual = [sorted(s[i] for s in self.seen)[k] for i in range(len(c))]
        else:
            usual = [0] * len(c)
        look = self.zone or [True] * len(c)
        changed = sum(1 for v, u, z in zip(c, usual, look) if z and v >= max(FLOOR, TIMES * u + 3))
        return round(100 * changed / sum(look), 1)

    def differs(self, file: str, t: float) -> bool | None:
        """Does the picture differ (really) from the settled scene, e.g. a car that came and stayed? None: no
        fresh settled scene to tell by, or not a picture."""
        if self.ref is None or t - self.ref_t > STALE:
            return None
        try:
            return self._share(cells(self.ref, signature(file))) >= self.real
        except Exception:
            return None

    def score(self, file: str, t: float = 0.0) -> tuple[float | None, bool]:
        """(score, real change) of the picture taken at `t`."""
        self.skipped = True
        try:
            if broken(file):            # streaks: it is skipped, like one that isn't a picture
                return None, False
            sig = signature(file)
        except Exception:               # not a picture (cut short as it was written): it is skipped
            return None, False
        self.skipped = False
        prev, prev_t = self.prev, self.prev_t
        self.prev, self.prev_t = sig, t
        if prev is None:
            self.calm = False
            return None, False
        c = cells(prev, sig)
        score = self._share(c)
        if t - prev_t > RUN_GAP:        # a new run: the last one's end is the settled scene, if it ended calm
            if self.calm:
                self.ref, self.ref_t = prev, prev_t
            fresh = self.ref is not None and t - self.ref_t <= STALE
            real = fresh and self._share(cells(self.ref, sig)) >= self.real      # (no fresh one: not judged)
            self.calm = fresh and not real
        else:
            real = score >= self.real
            self.calm = not real
        self.seen = (self.seen + [c])[-MEMORY:]
        return score, real


class Stills(Scorer):
    """A camera's small stills. A real change is unlike the one before (STILL_GAP old at most) and unlike the settled
    scene too: the scene emptying again is none."""

    def score(self, file: str, t: float = 0.0) -> tuple[float | None, bool]:
        recent, settled = t - self.prev_t <= STILL_GAP, self.differs(file, t)
        score, _ = super().score(file, t)
        return score, score is not None and recent and score >= self.real and settled is not False


class Scores:
    def __init__(self, root: str, settings=lambda camera: {}) -> None:
        self.root, self.settings = root, settings      # settings(camera) -> {"sensitivity", "zone"}
        self.lock = threading.Lock()
        self.days: dict[tuple[str, str], dict] = {}     # (camera, day) -> {name: [score, real change]}
        self.seen: dict[tuple[str, str], dict] = {}     # (camera, day) -> {name: [the change score's verdict, found]}
        self.before: dict[str, list | None] = {}        # camera -> what the detector found in its picture before
        self.found = detect.found                       # (file) -> what the picture shows
        self.scorers: dict[str, Scorer] = {}
        self.stills: dict[str, Stills] = {}
        self.aside: set[tuple[str, str, str]] = set()   # (camera, day, name) of the pictures its Stills scorer judges
        self.ok: bool | None = None                      # is Pillow here

    def _file(self, camera: str, day: str) -> str:
        return os.path.join(self.root, *camera.split("/"), day + ".scores.json")

    def _day(self, camera: str, day: str) -> dict:
        key = (camera, day)
        if key not in self.days:
            try:
                with open(self._file(camera, day)) as f:
                    d = json.load(f)
                self.days[key] = d["scores"] if d.get("version") == VERSION else {}
                self.seen.setdefault(key, d.get("seen") if isinstance(d.get("seen"), dict) else {})
            except (OSError, ValueError, KeyError, AttributeError):
                self.days[key] = {}
            self.seen.setdefault(key, {})
        return self.days[key]

    def _save(self, camera: str, day: str) -> None:
        path = self._file(camera, day)
        fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w") as f:
            d = {"version": VERSION, "scores": self.days[(camera, day)]}
            if self.seen.get((camera, day)):
                d["seen"] = self.seen[(camera, day)]
            json.dump(d, f, separators=(",", ":"))
        os.replace(path + ".new", path)

    def _camera_days(self, camera: str) -> list[str]:
        try:
            folder = os.path.join(self.root, *camera.split("/"))
            return sorted(d for d in os.listdir(folder) if DAY.match(d) and os.path.isdir(os.path.join(folder, d)))
        except OSError:
            return []

    def _pictures(self, camera: str, day: str) -> list[str]:
        try:
            return sorted(n for n in os.listdir(os.path.join(self.root, *camera.split("/"), day)) if SHOT.match(n))
        except OSError:
            return []

    @staticmethod
    def _time(day: str, name: str) -> float:
        return seen_at(day, name)

    def _scorer(self, camera: str, kind=Scorer) -> Scorer:
        st = self.settings(camera) or {}
        return kind(threshold(st.get("sensitivity", 5)), zone_cells(st.get("zone")))

    def update(self, camera: str, most: int = 100000) -> int:
        """Score the camera's pictures that have none yet (`most` at a time); how many were scored."""
        if self.ok is None:
            try:
                import PIL  # noqa: F401
                self.ok = True
            except ImportError:
                self.ok = False
        if not self.ok:
            return 0
        with self.lock:
            done, folder = 0, os.path.join(self.root, *camera.split("/"))
            days = self._camera_days(camera)
            todo = [(d, n) for d in days for n in self._pictures(camera, d) if n not in self._day(camera, d)]
            if not todo:
                return 0
            first = todo[0]
            # (after a restart: the pictures just before teach the scorer what this camera usually does, again)
            if camera not in self.scorers:
                self.scorers[camera] = sc = self._scorer(camera)
                self.stills[camera] = self._scorer(camera, Stills)
                before = [(d, n) for d in days if d <= first[0] for n in self._pictures(camera, d) if (d, n) < first]
                for d, n in before[-(MEMORY + 1):]:
                    f = os.path.join(folder, d, n)
                    sc.score(f, self._time(d, n))
                    if small(f):
                        self.stills[camera].score(f, self._time(d, n))
                    self._day(camera, d)
                    self.before[camera] = (self.seen[(camera, d)].get(n) or [None, None])[1]
            dirty = set()
            st = self.settings(camera) or {}
            look = bool(st.get("detect")) and detect.ready()
            least, zone = detect.least(st.get("sensitivity", 5)), zone_cells(st.get("zone"))
            for d, n in todo[:most]:
                f, sc, aside = os.path.join(folder, d, n), self.scorers[camera], (camera, d, n) in self.aside
                if small(f):                    # (its stills know the small ones of its runs too)
                    still = self.stills[camera].score(f, self._time(d, n))
                    aside = aside and still
                else:
                    aside = False
                self.aside.discard((camera, d, n))
                score, real = aside or sc.score(f, self._time(d, n))
                if aside:
                    sc = self.stills[camera]
                if look:
                    self._day(camera, d)
                    old = self.seen[(camera, d)].get(n)
                    if old is not None:                 # looked at before (scored again): only the verdict is new
                        found = old[1]
                    elif sc.skipped or time.time() - self._time(d, n) > DETECT_BACK:
                        found = None    # broken: not judged; an old one never looked at: the change score's verdict stays
                    else:
                        found = self.found(os.path.join(folder, d, n))
                    if found is not None:
                        self.seen[(camera, d)][n] = [real, found]
                        changed = real or (score is not None and score >= sc.real / 2)     # (at least a little)
                        real = bool(detect.hit(found, self.before.get(camera), zone, least, changed))
                        self.before[camera] = found
                self._day(camera, d)[n] = [score, real]
                dirty.add(d)
                done += 1
            for d in dirty:
                try:
                    self._save(camera, d)
                except OSError:
                    pass
            for (c, d) in [k for k in self.days if k[0] == camera and k[1] not in days]:   # days that were dropped
                del self.days[(c, d)]
                self.seen.pop((c, d), None)
                try:
                    os.remove(self._file(c, d))
                except OSError:
                    pass
            return done

    def known(self, camera: str, day: str) -> dict:
        """{name: [score, real change]} of the pictures of that day scored so far."""
        with self.lock:
            return dict(self._day(camera, day))

    def differs(self, camera: str, file: str, t: float) -> bool | None:
        """Scorer.differs of the camera's scorer (None before it has scored anything)."""
        with self.lock:
            sc = self.scorers.get(camera)
            return sc.differs(file, t) if sc else None

    def verdict(self, camera: str, day: str, name: str) -> tuple[float | None, bool, bool]:
        """(change score, real change, was it judged) of a scored picture. Not judged: broken, or the first one
        ever with nothing to compare it with (a picture the detector looked at is always judged)."""
        with self.lock:
            got = self._day(camera, day).get(name)
            looked = name in self.seen.get((camera, day), {})
        return (got[0], bool(got[1]), got[0] is not None or looked) if got else (None, False, False)

    def reset(self, camera: str) -> None:
        """Forget the camera's scores (its zone or sensitivity changed): update() works them out again."""
        with self.lock:
            self.scorers.pop(camera, None)
            self.before.pop(camera, None)
            for d in self._camera_days(camera):
                self._day(camera, d)                    # (what the detector found is kept, and saved again)
                self.days[(camera, d)] = {}
                try:
                    if self.seen.get((camera, d)):
                        self._save(camera, d)
                    else:
                        os.remove(self._file(camera, d))
                except OSError:
                    pass
