"""A Ring camera's stills while its own sensor is deaf, and its two kinds of picture judged apart."""
import asyncio
import io

from homekit_mqtt import snapshots
from homekit_mqtt.camscore import Scores
from tests.test_snapshots import P, _scripted


def _deaf(monkeypatch, seconds):
    monkeypatch.setattr(snapshots, "DEAF", seconds)
    monkeypatch.setattr(snapshots, "STILL_EVERY", 0.2)


def _sensor(s):
    s.on_values(P, {(7, 21): True}, True)
    s.on_values(P, {(7, 21): False}, True)


def test_somebody_while_the_sensor_is_deaf_makes_the_alert(tmp_path, monkeypatch):
    s, pics, clean, _ = _scripted(tmp_path, monkeypatch, {6: True}, lambda i: False)
    _deaf(monkeypatch, 2.5)

    async def go():
        _sensor(s)
        await asyncio.sleep(1.0)
        assert s.moving and clean == []
        await asyncio.sleep(2.2)
        assert not s.moving and not s.poke and clean == [True, False]
        n = len(pics)
        await asyncio.sleep(0.5)
        assert len(pics) == n                       # the sensor can go off again: no more
    asyncio.run(go())


def test_the_sensor_after_all_is_a_run_again(tmp_path, monkeypatch):
    s, pics, clean, _ = _scripted(tmp_path, monkeypatch, {}, lambda i: False)
    _deaf(monkeypatch, 1.5)
    runs, motion = [], s._motion

    async def counted(camera, token):
        runs.append(1)
        await motion(camera, token)
    s._motion = counted

    async def go():
        _sensor(s)
        await asyncio.sleep(1.0)
        _sensor(s)
        await asyncio.sleep(0.3)
        assert len(runs) == 2
        await asyncio.sleep(2.0)
        assert not s.moving
    asyncio.run(go())


def test_stills_are_judged_among_the_small_pictures(tmp_path):
    from PIL import Image, ImageDraw
    day = tmp_path / "A" / "B" / "2026-12-27"
    day.mkdir(parents=True)
    s = Scores(str(tmp_path))

    def shot(name, size, someone, still=True, tint=120):
        im = Image.new("RGB", size, (tint, tint, tint))
        w, h = size
        d = ImageDraw.Draw(im)
        d.rectangle([0.1 * w, 0.5 * h, 0.3 * w, 0.9 * h], fill=(60, 60, 60) if w <= 640 else (240, 240, 240))
        if someone:
            d.rectangle([0.6 * w, 0.2 * h, 0.8 * w, 0.9 * h], fill=(20, 20, 20))
        out = io.BytesIO()
        im.save(out, "JPEG")
        if still:
            s.aside.add(("A/B", "2026-12-27", f"{name}-motion.jpg"))
        (day / f"{name}-motion.jpg").write_bytes(out.getvalue())
        s.update("A/B")
        return s.verdict("A/B", "2026-12-27", f"{name}-motion.jpg")[1]
    small, full = (640, 360), (1920, 1080)
    shot("095500", small, False, still=False)
    shot("095510", small, False, still=False)          # calm: the settled scene
    shot("100000", small, True, still=False)           # a run: someone,
    shot("100002", full, False, still=False)           # who is gone by its full-size pictures
    assert not shot("100040", small, False)            # …and that they went is no change
    assert shot("100050", small, True)                 # somebody else is
    assert not shot("100100", small, False)
    assert not s.aside


def test_pictures_go_by_when_they_were_seen(tmp_path):
    # the gate, 28 Dec 14:01: a picture asked for at 14:01:50 showed Roni as they passed, some 10 s before
    from PIL import Image
    from tests.test_snapshots import _snaps
    s, _, _ = _snaps(tmp_path)
    cam = "Home/Doorbell Cam"

    def pic(w):
        out = io.BytesIO()
        Image.new("RGB", (w, w * 9 // 16)).save(out, "JPEG")
        return out.getvalue()
    small, full = pic(640), pic(1920)
    assert s._seen(cam, full, 1000.0) == 1000.0                     # not a Ring: as asked
    s.set_settings(cam, {"kind": "ring"})
    assert s._seen(cam, small, 1000.0) == 1000.0                    # its cloud still
    assert s._seen(cam, full, 1002.0) == 1002.0                     # the stream starts: nothing older
    assert s._seen(cam, full, 1006.0) == 1002.0
    assert s._seen(cam, full, 1020.0) == 1020.0 - snapshots.BUFFER
    assert s._seen(cam, small, 1030.0) == 1030.0                    # it ended
    assert s._seen(cam, full, 1032.0) == 1032.0                     # …and starts again
    assert s._time_of("/x/2026-12-28/140137-motion.jpg") % 60 == 37
