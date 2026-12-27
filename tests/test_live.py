"""Looking on while a Ring camera's own sensor is deaf, with its live stream held open."""
import asyncio

import pytest

from homekit_mqtt import config, live, snapshots
from tests.test_snapshots import P, _scripted

CAM = "Home/Doorbell Cam"


def _awake(monkeypatch, s, seconds):
    monkeypatch.setattr(snapshots, "AWAKE", seconds)
    monkeypatch.setattr(snapshots, "AWAKE_EVERY", 0.2)
    s.cfg.live = {CAM: "rtsp://127.0.0.1:1/x"}
    held = []

    async def hold(camera, url):
        held.append("on")
        try:
            await asyncio.sleep(60)
        finally:
            held.append("off")
    monkeypatch.setattr(snapshots, "hold", hold)
    return held


def _sensor(s):
    s.on_values(P, {(7, 21): True}, True)
    s.on_values(P, {(7, 21): False}, True)


def test_someone_in_the_blind_minute_makes_the_alert(tmp_path, monkeypatch):
    # the gate, 27 Dec 08:24: the street set the sensor off, the run was calm, then someone came
    s, pics, clean, _ = _scripted(tmp_path, monkeypatch, {8: True}, lambda i: False)
    held = _awake(monkeypatch, s, 3.0)

    async def go():
        _sensor(s)
        await asyncio.sleep(1.0)
        assert s.moving and clean == [] and held == ["on"]       # calm, and still looking
        await asyncio.sleep(1.4)
        assert clean[:1] == [True]
        await asyncio.sleep(2.5)
        assert not s.moving and clean == [True, False] and held == ["on", "off"]
    asyncio.run(go())


def test_the_stream_is_let_go_once_the_sensor_can_go_off_again(tmp_path, monkeypatch):
    s, pics, clean, _ = _scripted(tmp_path, monkeypatch, {}, lambda i: False)
    held = _awake(monkeypatch, s, 1.5)

    async def go():
        _sensor(s)
        await asyncio.sleep(1.2)
        assert s.moving and held == ["on"]
        await asyncio.sleep(1.0)
        assert not s.moving and held == ["on", "off"] and clean == [] and not s.holds
    asyncio.run(go())


def test_a_camera_without_a_live_address_ends_as_before(tmp_path, monkeypatch):
    s, pics, clean, _ = _scripted(tmp_path, monkeypatch, {}, lambda i: False)
    held = _awake(monkeypatch, s, 3.0)
    s.cfg.live = {}

    async def go():
        _sensor(s)
        await asyncio.sleep(1.2)
        assert not s.moving and held == []
    asyncio.run(go())


SDP = "v=0\r\nm=audio 0 RTP/AVP 97\r\na=control:streamid=2\r\nm=video 0 RTP/AVP 96\r\na=control:streamid=0\r\n"


def test_the_video_track_of_a_description():
    assert live.track("rtsp://h/x", SDP) == "rtsp://h/x/streamid=0"
    with pytest.raises(ValueError):
        live.track("rtsp://h/x", "v=0\r\nm=audio 0 RTP/AVP 97\r\na=control:a\r\n")


def test_watch_plays_the_video_and_reads_until_it_ends():
    asked = []

    async def server(r, w):
        for body in (SDP, "", ""):
            asked.append((await r.readuntil(b"\r\n\r\n")).decode().split("\r\n"))
            w.write(f"RTSP/1.0 200 OK\r\nSession: 42;timeout=60\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())
        w.write(b"$" * 200_000)
        await w.drain()
        w.close()

    async def go():
        async with await asyncio.start_server(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            await asyncio.wait_for(live.watch(f"rtsp://127.0.0.1:{port}/abc"), 5)
    asyncio.run(go())
    assert [a[0].split(" ")[0] for a in asked] == ["DESCRIBE", "SETUP", "PLAY"]
    assert asked[1][0].endswith("/abc/streamid=0 RTSP/1.0") and "Session: 42" in asked[2]


def test_live_config():
    assert config.parse({"snapshots": {"live": {"A/B": "rtsp://h/x"}}}).snapshots.live == {"A/B": "rtsp://h/x"}
    with pytest.raises(config.ConfigError):
        config.parse({"snapshots": {"live": {"A/B": "http://h/x"}}})
