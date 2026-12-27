"""A Ring camera's run from its live stream: open exactly while its pictures are judged."""
import asyncio
import os
import threading
import time
from contextlib import aclosing

import pytest

from homekit_mqtt import config, live, snapshots
from tests.test_snapshots import P, _scripted

CAM = "Home/Doorbell Cam"


def _setup(tmp_path, monkeypatch, verdicts, quiet=1.0, most=30.0, streams=None):
    """A picture every 0.1 s, judged by `verdicts`; `streams`: how many pictures each opened stream gives (None: no end)."""
    s, pics, clean, folder = _scripted(tmp_path, monkeypatch, verdicts, lambda i: False)
    for k, v in (("LIVE_QUIET", quiet), ("LIVE_MOST", most), ("LIVE_CALM", 0.35), ("LIVE_KEEP", 0.45)):
        monkeypatch.setattr(snapshots, k, v)
    s.cfg.live = {CAM: "rtsp://127.0.0.1:1/x"}
    stream, stills = [], s.save

    async def frames(url):
        stream.append("open")
        left = streams.pop(0) if streams else None
        try:
            while left is None or left > 0:
                await asyncio.sleep(0.1)
                yield b"frame"
                left = None if left is None else left - 1
        finally:
            stream.append("closed")

    async def save(camera, reason, gap=True, data=None, still=False):
        path = await stills(camera, reason, gap)
        if data is None:
            stream.append("still")
        return path
    monkeypatch.setattr(snapshots, "frames", frames)
    s.save = save
    return s, pics, clean, folder, stream


def _sensor(s):
    s.on_values(P, {(7, 21): True}, True)
    s.on_values(P, {(7, 21): False}, True)


def test_quiet_a_while_and_the_stream_is_closed(tmp_path, monkeypatch):
    s, pics, clean, folder, stream = _setup(tmp_path, monkeypatch, {})

    async def go():
        _sensor(s)
        await asyncio.sleep(0.7)
        assert s.moving and stream == ["open"]
        await asyncio.sleep(0.8)
        assert not s.moving and stream == ["open", "closed"] and clean == [] and CAM in s.closed
        _sensor(s)                                           # the sensor again: another run
        await asyncio.sleep(0.2)
        assert stream == ["open", "closed", "open"] and CAM not in s.closed
    asyncio.run(go())
    assert len(os.listdir(folder)) < len(pics) / 2           # the calm ones mostly not kept


def test_every_change_starts_the_quiet_minute_again(tmp_path, monkeypatch):
    # the gate, 27 Dec: the street set the sensor off, and somebody came long after it went silent
    s, pics, clean, _, stream = _setup(tmp_path, monkeypatch, {5: True, 10: True}, quiet=1.2)

    async def go():
        _sensor(s)
        await asyncio.sleep(1.9)                             # (the first change alone would have ended by now)
        assert s.moving and stream == ["open"] and clean[:3] == [True, False, True]
        await asyncio.sleep(1.6)
        assert not s.moving and stream == ["open", "closed"] and clean == [True, False, True, False]
    asyncio.run(go())


def test_a_scene_that_never_rests_ends_all_the_same(tmp_path, monkeypatch):
    s, pics, clean, _, stream = _setup(tmp_path, monkeypatch, dict.fromkeys(range(500), True), most=1.0)

    async def go():
        _sensor(s)
        await asyncio.sleep(1.5)
        assert not s.moving and stream == ["open", "closed"] and clean == [True, False]
    asyncio.run(go())


def test_a_stream_that_ends_early_is_opened_again(tmp_path, monkeypatch):
    s, pics, clean, _, stream = _setup(tmp_path, monkeypatch, {}, streams=[3, None])

    async def go():
        _sensor(s)
        await asyncio.sleep(1.6)
        assert not s.moving and stream == ["open", "closed", "open", "closed"]
    asyncio.run(go())


def test_no_stream_and_the_stills_do_the_work(tmp_path, monkeypatch):
    s, pics, clean, _, stream = _setup(tmp_path, monkeypatch, {0: True}, streams=[0])

    async def go():
        _sensor(s)
        await asyncio.sleep(1.5)
        assert stream[:3] == ["open", "closed", "still"] and clean == [True, False] and not s.moving
    asyncio.run(go())


def test_a_bell_during_a_run_is_kept_as_one(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, "BELL_AFTER", 0.5)
    s, pics, clean, _, stream = _setup(tmp_path, monkeypatch, {})
    s.triggers[(P, 7, 99)] = "bell"

    async def go():
        _sensor(s)
        await asyncio.sleep(0.4)
        s.on_values(P, {(7, 99): 0}, True)
        await asyncio.sleep(0.3)
        assert stream == ["open"] and pics[-1].endswith("-bell.jpg")
    asyncio.run(go())


def _film(path):
    av = pytest.importorskip("av")
    from PIL import Image
    with av.open(path, "w") as out:
        v = out.add_stream("mpeg4", rate=10)
        v.width, v.height, v.pix_fmt, v.gop_size = 320, 180, "yuv420p", 5
        for i in range(50):
            for p in v.encode(av.VideoFrame.from_image(Image.new("RGB", (320, 180), (i * 5, 90, 90)))):
                out.mux(p)
        for p in v.encode():
            out.mux(p)


def test_pictures_of_a_real_stream_and_its_reader_ends_with_us(tmp_path, monkeypatch):
    film = str(tmp_path / "film.mp4")
    _film(film)
    monkeypatch.setattr(live, "APART", 0.0)
    ended = []
    read = live._read
    monkeypatch.setattr(live, "_read", lambda *a: (read(*a), ended.append(threading.current_thread().name)))

    async def go():
        got = [f async for f in live.frames(film)]
        assert got and all(f[:2] == b"\xff\xd8" for f in got) and len(ended) == 1
        async with aclosing(live.frames(film)) as pictures:
            async for _ in pictures:
                break
        assert len(ended) == 2                                # closed when we are done, not some time later
        t = time.monotonic()
        assert [f async for f in live.frames(str(tmp_path / "none.mp4"))] == [] and time.monotonic() - t < 2
    asyncio.run(go())


def test_a_frame_with_a_part_missing_is_damaged():
    # the gate, 27 Dec 12:22: the first frame's bottom was plain green, and that made an alert
    av = pytest.importorskip("av")
    from PIL import Image

    def frame(gone):
        f = av.VideoFrame.from_image(Image.new("RGB", (320, 180), (0, 0, 0))).reformat(format="yuv420p")
        for plane in f.planes:
            rows = [bytes(plane)[y * plane.line_size:(y + 1) * plane.line_size] for y in range(plane.height)]
            keep = plane.height - round(plane.height * gone)
            plane.update(b"".join(rows[:keep]) + bytes(plane.line_size * (plane.height - keep)))
        return f
    assert live.damaged(frame(0.07)) and not live.damaged(frame(0))       # (a black night is not damage)


def test_live_config():
    assert config.parse({"snapshots": {"live": {"A/B": "rtsp://h/x"}}}).snapshots.live == {"A/B": "rtsp://h/x"}
    with pytest.raises(config.ConfigError):
        config.parse({"snapshots": {"live": {"A/B": "http://h/x"}}})
