"""Keep a camera's live stream running: a bare RTSP client that asks for the video and throws it away.

A Ring camera's stills are only fresh while its live stream runs; otherwise it answers with a cloud still that
changes every 20-30 s. Scrypted runs the stream while anybody is watching, and gives each camera an RTSP address of
its own (its "RTSP Rebroadcast Url (Muted)"). Being connected there is enough, so nothing is decoded here: the
pictures still come from the camera's HomeKit still, which Scrypted then takes from the running stream."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

log = logging.getLogger("homekit_mqtt.live")

SILENT = 20.0        # seconds without an answer or any video: the connection is given up
AGAIN = 5.0          # seconds before another try when the stream ended or couldn't be had


def track(url: str, sdp: str) -> str:
    """The address of the video track that a stream's description (SDP) names."""
    video = False
    for line in sdp.splitlines():
        if line.startswith("m="):
            video = line.startswith("m=video")
        elif video and line.startswith("a=control:"):
            control = line[len("a=control:"):].strip()
            return control if "://" in control else url.rstrip("/") + "/" + control
    raise ValueError("the stream has no video")


async def watch(url: str) -> None:
    """Connect, play, and read until the stream ends (or this is cancelled)."""
    at = urlsplit(url)
    reader, writer = await asyncio.wait_for(asyncio.open_connection(at.hostname, at.port or 554), SILENT)
    try:
        async def ask(n: int, method: str, target: str, *headers: str) -> tuple[dict, str]:
            writer.write("\r\n".join([f"{method} {target} RTSP/1.0", f"CSeq: {n}", *headers, "", ""]).encode())
            await writer.drain()
            first, *rest = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), SILENT)).decode().strip().split("\r\n")
            if first.split(" ")[1:2] != ["200"]:
                raise ValueError(f"{method}: {first}")
            got = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in rest)}
            size = int(got.get("content-length") or 0)
            return got, (await asyncio.wait_for(reader.readexactly(size), SILENT)).decode() if size else ""

        _, sdp = await ask(1, "DESCRIBE", url, "Accept: application/sdp")
        got, _ = await ask(2, "SETUP", track(url, sdp), "Transport: RTP/AVP/TCP;unicast;interleaved=0-1")
        await ask(3, "PLAY", url, "Session: " + got.get("session", "").split(";")[0])
        while await asyncio.wait_for(reader.read(65536), SILENT):
            pass
    finally:
        writer.close()


async def hold(camera: str, url: str) -> None:
    """Keep the camera's stream running until cancelled. (The address is never logged: it is all it takes to look.)"""
    while True:
        try:
            await watch(url)
            log.info("%s: the live stream ended", camera)
        except (OSError, ValueError, EOFError, asyncio.TimeoutError, asyncio.LimitOverrunError) as e:
            log.warning("%s: no live stream (%s)", camera, type(e).__name__)
        await asyncio.sleep(AGAIN)
