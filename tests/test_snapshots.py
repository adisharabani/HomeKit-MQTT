import asyncio
import io
import json
import os
import time

from homekit_mqtt import config, layout as L
from homekit_mqtt.snapshots import Snapshots
from tests.support import info, t

P = "aa:bb"
JPEG = b"\xff\xd8" + b"x" * 1000


def _camera():
    return [{"aid": 7, "services": [info(1, "Doorbell Cam", "cam1"),
                                    {"iid": 10, "type": t("110"), "characteristics": [
                                        {"iid": 11, "type": t("120"), "perms": ["pr", "ev"], "format": "tlv8", "value": "AA=="}]},
                                    {"iid": 20, "type": t("85"), "characteristics": [
                                        {"iid": 21, "type": t("22"), "perms": ["pr", "ev"], "format": "bool", "value": False}]}]},
            {"aid": 8, "services": [info(1, "Lamp", "l1"), {"iid": 20, "type": t("85"), "characteristics": [
                {"iid": 21, "type": t("22"), "perms": ["pr", "ev"], "format": "bool", "value": False}]}]}]


def _snaps(tmp_path, **over):
    cfg = config.parse({"snapshots": {"every": 0, **over}})
    assert cfg.snapshots.enabled
    accs = L.parse_accessories(P, _camera())
    L.apply_layout(accs, L.empty_layout(), "Home")
    sent, taken = [], []

    async def take(link, aid, w, h):
        taken.append((link, aid))
        return JPEG
    s = Snapshots(cfg.snapshots, str(tmp_path), "pikit/", take, lambda tp, p, r: sent.append((tp, p, r)))
    s.set_cameras(P, _camera())
    s.listing({P: accs})
    return s, sent, taken


def test_motion_saves_within_limits(tmp_path):
    s, sent, taken = _snaps(tmp_path, per_day=2, min_gap=0)
    assert list(s.cameras) == ["Home/Doorbell Cam"]

    async def go():
        s.on_values(P, {(8, 21): True}, True)          # not a camera
        s.on_values(P, {(7, 21): True}, False)         # a read, not an event
        s.on_values(P, {(7, 21): False}, True)         # movement ended
        await asyncio.sleep(0.05)
        assert taken == []
        for _ in range(3):
            s.on_values(P, {(7, 21): True}, True)
            await asyncio.sleep(1.05)
    asyncio.run(go())
    day = os.path.join(tmp_path, "Home", "Doorbell Cam", time.strftime("%Y-%m-%d"))
    assert len(os.listdir(day)) == 2 and len(taken) == 2            # per_day
    assert json.loads(sent[0][1])["file"].endswith("-motion.jpg") and sent[0][2] is False


def test_a_picture_every_few_seconds_while_it_moves(tmp_path):
    s, sent, taken = _snaps(tmp_path, every=1, burst=10)
    real = s.take

    async def fresh(*a):                               # (a different picture each time; the same one again isn't kept)
        return bytearray(await real(*a) + bytes([len(taken)]))     # (as the real cameras answer)
    s.take = fresh

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(0.3)
        s.on_values(P, {(7, 21): True}, True)          # said again: still the same run
        await asyncio.sleep(2.0)
        assert len(taken) == 3                         # at 0, 1 and 2 s
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(1.3)
        assert len(taken) == 3 and not s.moving        # it ended: no more
    asyncio.run(go())
    assert len(os.listdir(os.path.join(tmp_path, "Home", "Doorbell Cam", time.strftime("%Y-%m-%d")))) == 3

    s, sent, taken = _snaps(tmp_path / "c", every=1, burst=10)

    async def short():                                 # over at once: still a second picture
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(0.2)
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(2.2)
        assert len(taken) == 2
    asyncio.run(short())
    assert len(os.listdir(os.path.join(tmp_path, "c", "Home", "Doorbell Cam", time.strftime("%Y-%m-%d")))) == 1   # the same picture twice

    s, sent, taken = _snaps(tmp_path / "b", every=1, burst=1)

    async def stuck():                                 # movement that never ends: `burst` ends the run
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(2.4)
        assert len(taken) == 2 and not s.moving
    asyncio.run(stuck())


def test_request_and_prune(tmp_path):
    s, sent, _ = _snaps(tmp_path, max_mb=1, days=2)

    async def go():
        assert not await s.command("pikit/Home/Lamp/Power State/set", "1")
        assert await s.command("pikit/$snapshot/Home/Doorbell Cam/set", "r1")
        assert await s.command("pikit/$snapshot/Home/Nope/set", "r2")
    asyncio.run(go())
    first = json.loads(sent[0][1])
    assert first["ok"] and first["id"] == "r1" and first["file"].endswith("-request.jpg")
    assert os.path.exists(os.path.join(tmp_path, first["file"])) and os.path.exists(os.path.join(tmp_path, "Home/Doorbell Cam/latest.jpg"))
    os.remove(os.path.join(tmp_path, first["file"]))
    assert json.loads(sent[1][1])["ok"] is False
    cam = os.path.join(tmp_path, "Home", "Doorbell Cam")
    old = time.strftime("%Y-%m-%d", time.localtime(time.time() - 5 * 86400))
    today = time.strftime("%Y-%m-%d")
    for day, n in ((old, 2), (today, 6)):
        os.makedirs(os.path.join(cam, day), exist_ok=True)
        for i in range(n):
            with open(os.path.join(cam, day, f"10000{i}-motion.jpg"), "wb") as f:
                f.write(b"x" * 300_000)
    s.prune()
    assert not os.path.exists(os.path.join(cam, old))                  # past `days`
    left = sorted(os.listdir(os.path.join(cam, today)))
    assert left == ["100003-motion.jpg", "100004-motion.jpg", "100005-motion.jpg"]   # under 1 MB: the oldest went
    assert s.total < 1_000_000


# ---------------------------------------------------------------------------- clean alerts (real pictures)
def _scene(person=False, n=0):
    import io
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (640, 360), (120, 130, 140))
    d = ImageDraw.Draw(im)
    d.rectangle((40, 200, 300, 340), fill=(60, 60, 60))
    if person:
        d.rectangle((400, 80, 520, 340), fill=(20, 20, 20))
    out = io.BytesIO()
    im.save(out, "JPEG")
    return out.getvalue() + bytes([n % 256])          # (never the very same bytes twice: that one isn't kept)


def _clean_snaps(tmp_path, scenes, **settings):
    s, sent, taken = _snaps(tmp_path, every=1, burst=20, min_gap=0)

    async def take(*a):
        taken.append(a)
        return bytearray(_scene(scenes[min(len(taken), len(scenes)) - 1], len(taken)))
    s.take = take
    said = []
    s.motion_out = lambda link, aid, iid, v: said.append(v)
    s.set_settings("Home/Doorbell Cam", settings)
    said.clear()                                          # (switching the cleaning on says the clean state once)
    return s, said, taken


def test_ring_pictures_go_on_until_it_is_quiet_and_the_clean_alert_follows_them(tmp_path, monkeypatch):
    from homekit_mqtt import snapshots as _s
    monkeypatch.setattr(_s, "DEAF", 0)
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "RING_MIN", 3.0)
    monkeypatch.setattr(snapshots, "RING_WINDOW", 12.0)
    #        0      1     2     3      4      5      6       (seconds; someone is there from 1 to 3)
    scenes = [False, True, True, False, False, False, False, False]
    s, said, taken = _clean_snaps(tmp_path, scenes, kind="ring", clean=True)
    cam = "Home/Doorbell Cam"

    async def go():
        assert s.on_values(P, {(7, 21): True}, True) == {(7, 21): False}     # published: the clean alert, not the sensor's
        await asyncio.sleep(1.5)
        s.on_values(P, {(7, 21): False}, True)                                # the sensor says "ended": the run goes on
        await asyncio.sleep(6.5)
        assert cam not in s.moving
    asyncio.run(go())
    assert len(taken) == 7 and said == [True, False]      # quiet after 3 calm pictures (4, 5, 6); on at 1, off after 3
    alerts = s.alerts[(cam, time.strftime("%Y-%m-%d"))]
    assert alerts["raw"][0][1] in (1, 2) and len(alerts["clean"]) == 1 and 2 <= alerts["clean"][0][1] <= 4
    assert alerts["clean"][0][0] - alerts["raw"][0][0] in (1, 2)
    assert os.path.exists(os.path.join(tmp_path, "Home", "Doorbell Cam", time.strftime("%Y-%m-%d") + ".scores.json"))


def test_apple_alert_needs_a_real_change_however_long_the_sensor_goes_on(tmp_path):
    cam = "Home/Doorbell Cam"
    s, said, taken = _clean_snaps(tmp_path, [False])

    async def flick():                                    # on for a moment, nothing in the pictures: no alert
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(0.4)
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(2.2)
    asyncio.run(flick())
    assert said == [] and len(taken) == 2

    async def stays():                                    # on for 3.5 s, still nothing to see: no alert either
        assert s.on_values(P, {(7, 21): True}, True) == {(7, 21): False}      # (cleaned without being asked to)
        await asyncio.sleep(3.5)
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(1.6)
    asyncio.run(stays())
    assert said == [] and cam not in s.clean_since and len(taken) >= 5
    alerts = s.alerts[(cam, time.strftime("%Y-%m-%d"))]
    assert len(alerts["raw"]) == 2 and not alerts.get("clean")

    s, said, taken = _clean_snaps(tmp_path / "b", [False, True, False])

    async def someone():                                  # short, but the second picture shows someone: an alert
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(0.4)
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(2.4)
    asyncio.run(someone())
    assert said == [True, False]
    s.set_settings(cam, {"clean": False})                 # cleaning off: the sensor's own again
    assert s.on_values(P, {(7, 21): True}, False) == {(7, 21): True} and not s.settings(cam)["clean"]


def test_settings_and_zone(tmp_path):
    import pytest
    from homekit_mqtt import camscore
    s, sent, _ = _snaps(tmp_path)
    cam = "Home/Doorbell Cam"

    async def go():
        assert await s.command(f"pikit/$snapshot/{cam}/settings/set", json.dumps({"kind": "ring", "sensitivity": 8, "zone": [[0, 0], [0.5, 0], [0.5, 1], [0, 1]]}))
        assert await s.command(f"pikit/$snapshot/{cam}/settings/set", json.dumps({"kind": "sony"}))
    asyncio.run(go())
    assert json.loads(sent[0][1])["settings"]["kind"] == "ring" and json.loads(sent[1][1])["ok"] is False
    assert json.load(open(os.path.join(tmp_path, "settings.json")))[cam]["sensitivity"] == 8
    with pytest.raises(ValueError):
        s.set_settings(cam, {"zone": [[0, 0], [2, 2], [1, 1]]})
    zone = camscore.zone_cells(s.settings(cam)["zone"])
    assert sum(zone) == camscore.CW * camscore.CH // 2 and zone[0] and not zone[camscore.CW - 1]
    assert camscore.threshold(5) == 3.0 and camscore.threshold(1) > camscore.threshold(10)
    import io
    f1, f2 = str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")
    open(f1, "wb").write(_scene(False))
    open(f2, "wb").write(_scene(True))                    # someone on the right: outside the zone (the left half)
    sc = camscore.Scorer(3.0, zone)
    sc.score(f1, 0)
    assert sc.score(f2, 2) == (0.0, False) and camscore.Scorer().score(f1, 0) == (None, False)
    whole = camscore.Scorer()
    whole.score(f1, 0)
    assert whole.score(f2, 2)[1] is True


def test_first_picture_of_an_alert_is_judged_against_the_settled_scene(tmp_path):
    from PIL import Image as PIL
    from PIL import ImageDraw
    from homekit_mqtt.camscore import Scorer

    def pic(name, person=False, car=False):
        im = PIL.new("RGB", (640, 360), (120, 130, 140))
        d = ImageDraw.Draw(im)
        d.rectangle((40, 200, 300, 340), fill=(60, 60, 60))
        if person:
            d.rectangle((400, 80, 520, 340), fill=(20, 20, 20))
        if car:
            d.rectangle((330, 150, 620, 300), fill=(200, 30, 30))
        f = str(tmp_path / f"{name}.jpg")
        im.save(f, "JPEG")
        return f
    empty, person, car = pic("e"), pic("p", person=True), pic("c", car=True)
    sc, t = Scorer(), 1000.0

    def run(*files):                       # an alert: its pictures 2 s apart, a minute after the last one
        nonlocal t
        t += 60
        out = []
        for f in files:
            t += 2
            out.append(sc.score(f, t)[1])
        return out
    assert run(*[empty] * 12) == [False] * 12
    assert run(person, person, empty) == [True, False, True]      # there from the first picture on; walks off as it ends
    assert run(empty, empty) == [False, False]                    # the false alert after it: the settled scene, no change
    assert run(person, empty, empty) == [True, True, False]
    assert run(car, car, car) == [True, False, False]             # a car parks and stays: the new settled scene
    assert run(car, car) == [False, False]
    t += 3600                                                     # much later the settled scene judges nothing
    assert run(empty, empty) == [False, False]
    assert run(empty, empty) == [False, False]


def test_ring_takes_another_picture_right_after_its_first_full_size_one(tmp_path, monkeypatch):
    import io
    from PIL import Image
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "RING_MIN", 1.0)
    monkeypatch.setattr(snapshots, "RING_WINDOW", 2.5)
    monkeypatch.setattr(snapshots, "QUIET", 10)
    s, sent, taken = _snaps(tmp_path, every=1, burst=20, min_gap=0)
    s.set_settings("Home/Doorbell Cam", {"kind": "ring"})

    def jpeg(w, n):
        out = io.BytesIO()
        Image.new("RGB", (w, w * 9 // 16), (n * 20 % 256, 100, 100)).save(out, "JPEG")
        return out.getvalue()
    times = []

    async def take(*a):
        taken.append(a)
        times.append(time.monotonic())
        return jpeg(640 if len(taken) == 1 else 1280, len(taken))      # the small cloud still first
    s.take = take

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(3.5)
    asyncio.run(go())
    day = os.path.join(tmp_path, "Home", "Doorbell Cam", time.strftime("%Y-%m-%d"))
    pics = [f for f in os.listdir(day) if f.endswith(".jpg")]
    assert len(taken) == 4 and len(pics) == 4                  # 0 s, 1 s + the extra one, 2 s; no name overwritten
    assert 0.4 <= times[2] - times[1] <= 0.7                   # the extra one: right after the first full-size one
    assert times[3] - times[2] >= 0.3                          # and only that once


def _streaked(tmp_path, name, from_row=None, night=False):
    """A picture like a camera's, streaked from `from_row` down (each row a copy of that one), as a broken frame is."""
    from PIL import Image
    im = Image.open(io.BytesIO(_scene(True, 1))).convert("RGB").resize((1280, 720)) if not night else \
        Image.new("RGB", (1280, 720), (20, 22, 30))
    if from_row is not None:
        row = im.crop((0, from_row, 1280, from_row + 1))
        for y in range(from_row, 720):
            im.paste(row, (0, y))
    path = os.path.join(tmp_path, name)
    im.save(path, "JPEG")
    return path


def test_broken_pictures_are_told_apart(tmp_path):
    from homekit_mqtt.camscore import broken
    assert broken(_streaked(tmp_path, "a.jpg", 400))              # streaks from the middle down
    assert broken(_streaked(tmp_path, "b.jpg", 680))              # only a thin band at the bottom
    assert not broken(_streaked(tmp_path, "c.jpg"))               # a whole picture
    assert not broken(_streaked(tmp_path, "d.jpg", 400, night=True))   # an even, dark floor at night


def test_a_broken_picture_is_not_scored_and_the_next_is_compared_with_the_one_before(tmp_path):
    from homekit_mqtt.camscore import Scorer
    sc = Scorer()
    sc.score(_streaked(tmp_path, "1.jpg"), 0.0)
    assert sc.score(_streaked(tmp_path, "2.jpg", 400), 2.0) == (None, False)
    score, real = sc.score(_streaked(tmp_path, "3.jpg"), 4.0)
    assert score == 0 and not real                                # like 1, not "changed" against the broken 2


def test_pictures_of_quiet_motion_go_after_a_day(tmp_path):
    from homekit_mqtt.camscore import VERSION
    s, sent, taken = _snaps(tmp_path)
    cam, day = "Home/Doorbell Cam", "2026-12-10"
    s.set_settings(cam, {"clean": True})
    folder = os.path.join(tmp_path, "Home", "Doorbell Cam")
    os.makedirs(os.path.join(folder, day))
    runs = {"quiet": ["100000", "100002", "100004"],          # judged, nothing real: goes
            "real": ["110000", "110002"],                     # a real change in it: stays
            "alert": ["120000", "120002"],                    # nothing real, though an alert of the old kind was noted: goes
            "broken": ["130000", "130002"],                   # only one picture really compared: stays
            "unscored": ["140000", "140002"]}                 # not judged yet: stays
    scores = {}
    for kind, times in runs.items():
        for k, t in enumerate(times):
            open(os.path.join(folder, day, f"{t}-motion.jpg"), "wb").write(JPEG)
            if kind != "unscored":
                scores[f"{t}-motion.jpg"] = [None, False] if kind == "broken" and k else [1.0, kind == "real" and k == 1]
    open(os.path.join(folder, day, "100003-bell.jpg"), "wb").write(JPEG)        # a bell picture always stays
    json.dump({"version": VERSION, "scores": scores}, open(os.path.join(folder, day + ".scores.json"), "w"))
    t0 = time.mktime(time.strptime(day + "120000", "%Y-%m-%d%H%M%S"))
    json.dump({"raw": [[t0 - 7200, 30]], "clean": [[int(t0) + 1, 5]]}, open(os.path.join(folder, day + ".alerts.json"), "w"))
    assert s.drop_quiet(t0 + 3600) == 0                       # not a day old yet
    assert s.drop_quiet(t0 + 2 * 86400) == 5
    left = sorted(os.listdir(os.path.join(folder, day)))
    assert "100003-bell.jpg" in left and not any(n.startswith("1000") and "motion" in n for n in left) and len(left) == 7
    s.set_settings(cam, {"clean": False})                    # alerts not cleaned: nothing is dropped
    s.cfg.quiet_hours = 24
    assert s.drop_quiet(t0 + 3 * 86400) == 0


def test_a_full_day_makes_room_by_dropping_quiet_pictures(tmp_path):
    from homekit_mqtt.camscore import VERSION
    s, sent, taken = _snaps(tmp_path, per_day=3, min_gap=0)
    cam, day = "Home/Doorbell Cam", time.strftime("%Y-%m-%d")
    assert s.settings(cam)["clean"]                           # cleaned unless told otherwise
    assert "min_seconds" not in s.set_settings(cam, {"min_seconds": 3})       # a setting of before: dropped quietly
    folder = os.path.join(tmp_path, "Home", "Doorbell Cam")
    os.makedirs(os.path.join(folder, day))
    old = time.time() - 600
    names = [time.strftime("%H%M%S", time.localtime(old + k)) + "-motion.jpg" for k in (0, 2, 4)]
    for n in names:
        open(os.path.join(folder, day, n), "wb").write(JPEG)
    json.dump({"version": VERSION, "scores": {n: [0.0, False] for n in names}}, open(os.path.join(folder, day + ".scores.json"), "w"))
    json.dump({"raw": [[int(old), 5]]}, open(os.path.join(folder, day + ".alerts.json"), "w"))

    async def go():
        return await s.save(cam, "motion"), await s.save(cam, "bell")
    first, second = asyncio.run(go())
    assert first and second and not any(os.path.exists(os.path.join(folder, day, n)) for n in names)


def test_a_ring_is_a_run_of_pictures_judged_like_any_other(tmp_path, monkeypatch):
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "BELL_AFTER", 2.5)
    s, sent, taken = _snaps(tmp_path, every=1, burst=10)
    s.triggers[(P, 7, 21)] = "bell"                    # (the test camera's sensor, as its bell)
    real = s.take

    async def fresh(*a):
        return bytearray(await real(*a) + bytes([len(taken)]))
    s.take = fresh
    judged = []

    async def judge(camera, path):
        judged.append(os.path.basename(path))
        return len(judged) == 2                        # whoever rang walks into view in the second picture
    s._real = judge

    async def go():
        s.on_values(P, {(7, 21): 0}, True)
        await asyncio.sleep(1.5)
        assert "Home/Doorbell Cam" in s.clean_since                # a clean alert, from a bell picture
        await asyncio.sleep(1.8)
    asyncio.run(go())
    day = os.path.join(tmp_path, "Home", "Doorbell Cam", time.strftime("%Y-%m-%d"))
    assert len(taken) == 3 and not s.moving and not s.clean_since   # at 0, 1 and 2 s; over with the bell's time
    assert len(judged) == 3 and all(n.endswith("-bell.jpg") for n in os.listdir(day))


def _scripted(tmp_path, monkeypatch, verdicts, differs):
    """A Ring camera whose pictures' verdicts (real change?) and likeness to the settled scene come from lists."""
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "DEAF", 0)            # (the stills after a run: test_stills.py)
    monkeypatch.setattr(snapshots, "RING_MIN", 0.0)
    monkeypatch.setattr(snapshots, "QUIET", 2)
    monkeypatch.setattr(snapshots, "EXTRA_AFTER", 0)
    monkeypatch.setattr(snapshots, "WATCH_EVERY", 0)
    monkeypatch.setattr(snapshots, "LINGER_EVERY", 0)
    s, sent, taken = _snaps(tmp_path, every=0.2, burst=20, min_gap=0)
    s.set_settings("Home/Doorbell Cam", {"kind": "ring"})
    pics, clean = [], []
    folder = os.path.join(tmp_path, "pics")
    os.makedirs(folder, exist_ok=True)

    async def save(camera, reason, gap=True, still=False):
        p = os.path.join(folder, f"{len(pics):03d}-{reason}.jpg")
        open(p, "wb").write(JPEG)
        pics.append(p)
        return p

    async def real(camera, path):
        i = pics.index(path)
        return verdicts.get(i, False)
    s.save, s._real = save, real
    s.scores.differs = lambda camera, path, t: differs(pics.index(path))
    orig = s._clean
    s._clean = lambda camera, on, t: (on != (camera in s.clean_since) and clean.append(on), orig(camera, on, t))
    return s, pics, clean, folder


def test_a_ring_run_that_ends_with_a_car_still_there_keeps_watching(tmp_path, monkeypatch):
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "WATCH", 30.0)
    monkeypatch.setattr(snapshots, "WATCH_KEEP", 1.0)
    # a car comes (0), stays (1, 2: calm, still unlike before), the driver gets out (8), then all is calm
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {0: True, 8: True}, lambda i: i < 14)

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        s.on_values(P, {(7, 21): False}, True)              # (the sensor's own end: not looked at for a while)
        await asyncio.sleep(1.4)
        assert clean[:2] == [True, False] and s.moving               # calm: the alert ended, still watching
        await asyncio.sleep(1.0)
        assert clean[:3] == [True, False, True]                     # the driver: the alert again, by the picture
        await asyncio.sleep(4.0)
        assert not s.moving and clean[-1] is False                  # back as it was (from 14 on): done
    asyncio.run(go())
    assert 16 <= len(pics) and len(os.listdir(folder)) < len(pics)  # calm pictures while watching mostly dropped


def test_the_cameras_own_sensor_ends_watching_at_once(tmp_path, monkeypatch):
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "WATCH", 30.0)
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {0: True}, lambda i: True)
    s.cfg.every = 0.5

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        s.on_values(P, {(7, 21): False}, True)              # (the sensor's own end: not looked at for a while)
        await asyncio.sleep(1.7)                                     # 0, 0.5, 1.0: calm, watching; 1.5 a watch picture
        assert s.moving and clean == [True, False]
        n = len(pics)
        s.on_values(P, {(7, 21): True}, True)                       # the sensor: a picture at once, not at 2.0
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(0.1)
        assert len(pics) == n + 1
    asyncio.run(go())


def test_no_watching_without_real_movement_or_when_the_scene_is_as_before(tmp_path, monkeypatch):
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {}, lambda i: True)     # nothing real: no alert, no watch

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        s.on_values(P, {(7, 21): False}, True)              # (the sensor's own end: not looked at for a while)
        await asyncio.sleep(1.0)
        assert not s.moving and clean == []
    asyncio.run(go())
    s, pics, clean, folder = _scripted(tmp_path / "b", monkeypatch, {0: True}, lambda i: False)   # it left again

    async def go2():
        s.on_values(P, {(7, 21): True}, True)
        s.on_values(P, {(7, 21): False}, True)              # (the sensor's own end: not looked at for a while)
        await asyncio.sleep(1.0)
        assert not s.moving and clean == [True, False]
    asyncio.run(go2())


def test_watching_ignores_the_switch_to_a_small_cloud_still(tmp_path, monkeypatch):
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "WATCH", 30.0)
    # the live stream ends at picture 5: small stills from then, the first one unlike the last full-size one
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {0: True, 5: True}, lambda i: True)
    monkeypatch.setattr(snapshots, "_width", lambda path: 1920 if int(os.path.basename(path)[:3]) < 5 else 640)

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        s.on_values(P, {(7, 21): False}, True)              # (the sensor's own end: not looked at for a while)
        await asyncio.sleep(1.6)
        assert len(pics) >= 7 and s.moving and clean == [True, False]     # still watching, no alert again
    asyncio.run(go())


def test_a_ring_run_goes_on_while_its_sensor_says_movement(tmp_path, monkeypatch):
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {}, lambda i: False)   # nothing real in view

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(1.2)
        assert s.moving                                      # calm, but the sensor is still on: still looking
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(0.6)
        assert not s.moving and clean == []                  # sensor off and calm: over, and no alert
    asyncio.run(go())


def test_a_near_miss_is_not_calm(tmp_path, monkeypatch):
    # someone stepping into the zone: 2.4 of 3 just as the sensor ends; the next picture shows them (real)
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {5: True}, lambda i: True)
    scores = {0: 0.0, 1: 0.0, 2: 0.5, 3: 0.5, 4: 2.4}
    real = s._real

    async def scored(camera, path):
        s.last_score[camera] = scores.get(pics.index(path), 0.0)
        return await real(camera, path)
    s._real = scored

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(0.7)
        s.on_values(P, {(7, 21): False}, True)                  # the sensor ends just before picture 4 (0.8 s)
        await asyncio.sleep(0.8)
        assert clean[:1] == [True]           # without the near miss the run would have ended at picture 4
    asyncio.run(go())


def test_watching_goes_on_after_a_sensor_run_that_showed_nothing(tmp_path, monkeypatch):
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "WATCH", 30.0)
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {0: True}, lambda i: True)

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(1.0)
        assert s.moving and clean == [True, False]              # watching
        s.on_values(P, {(7, 21): True}, True)                   # the sensor, but the pictures show nothing
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(1.5)
        assert s.moving and clean == [True, False]              # still watching, no alert
    asyncio.run(go())


def test_a_ring_gets_its_picture_even_while_a_motion_picture_is_fetched(tmp_path):
    s, sent, taken = _snaps(tmp_path)
    s.triggers[(P, 7, 21)] = "bell"

    async def go():
        s.busy.add("Home/Doorbell Cam")
        s.on_values(P, {(7, 21): 0}, True)
        await asyncio.sleep(0.2)
        assert taken == []
        s.busy.discard("Home/Doorbell Cam")
        await asyncio.sleep(0.5)
        assert len(taken) == 1
    asyncio.run(go())


def test_a_calm_ring_run_lingers_slowly_for_its_sensor_and_keeps_nothing_of_it(tmp_path, monkeypatch):
    from homekit_mqtt import snapshots
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {}, lambda i: False)
    monkeypatch.setattr(snapshots, "LINGER_EVERY", 0.6)

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(2.1)        # 0, 0.2 (calm: lingering from here), then 0.8, 1.4, 2.0 instead of every 0.2
        assert s.moving and len(pics) == 5
        s.on_values(P, {(7, 21): False}, True)
        await asyncio.sleep(0.8)
        assert not s.moving
    asyncio.run(go())
    assert len(os.listdir(folder)) == 2                  # the lingering ones were not kept


def test_a_ring_as_a_calm_run_ends_keeps_it_going_and_its_pictures_make_the_alert(tmp_path, monkeypatch):
    # the gate, 22 Dec 21:00: the sensor ends, the bell rings in the same second, whoever rang shows 4 s later
    from homekit_mqtt import snapshots
    monkeypatch.setattr(snapshots, "BELL_AFTER", 1.5)
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, {6: True}, lambda i: False)
    s.triggers[(P, 7, 99)] = "bell"

    async def go():
        s.on_values(P, {(7, 21): True}, True)
        await asyncio.sleep(0.5)                                # calm pictures at 0, 0.2, 0.4
        s.on_values(P, {(7, 21): False}, True)
        s.on_values(P, {(7, 99): 0}, True)                      # the bell: a picture at once, and on it goes
        await asyncio.sleep(0.1)
        assert len(pics) == 4 and pics[3].endswith("-bell.jpg")
        await asyncio.sleep(0.9)
        assert clean == [True]                                  # picture 6 (a bell picture) showed them
    asyncio.run(go())


def test_a_pictures_name_keeps_the_hundredths_of_when_it_was_seen():
    from homekit_mqtt.camscore import SHOT, seen_at, stamp
    t = time.mktime((2027, 1, 1, 18, 2, 13, 0, 0, -1))
    assert stamp(t + 0.456) == "180213.45" and stamp(t) == "180213.00"
    assert all(stamp(seen_at("2027-01-01", stamp(t + k / 100) + "-motion.jpg")) == stamp(t + k / 100) for k in range(100))
    assert seen_at("2027-01-01", "180213-motion.jpg") == t                              # an older one: whole seconds
    assert SHOT.match("180213.45-bell.jpg")[4] == SHOT.match("180213-bell.jpg")[4] == "bell"
    assert sorted(["180213.45-motion.jpg", "180214-motion.jpg", "180213-motion.jpg"])[0] == "180213-motion.jpg"
