import asyncio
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
