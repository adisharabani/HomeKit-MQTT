"""Pictures straight from a camera's live stream (RTSP), for as long as somebody takes them.

The stream is open exactly while frames() is being read: a Ring camera's own motion sensor says nothing while its
video is watched, so an open stream nobody looks at is a blind camera. Only the key frames are decoded (a Ring camera
sends one every 2 s, and each is a whole picture), which costs next to nothing.

Scrypted gives each camera such an address: "RTSP Rebroadcast Url (Muted)". It is never logged: it is all it takes to look."""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import time
from typing import AsyncIterator

log = logging.getLogger("homekit_mqtt.live")

SILENT = 15.0        # seconds to wait for the stream to open, or for its next picture, before giving it up
CLOSING = 20.0       # seconds the reader may take to let go of the stream before that is worth a warning
APART = 1.0          # seconds between two pictures at least


def damaged(frame) -> bool:
    """A frame of which a part never arrived (a stream's first one often is): the decoder says so, or leaves the
    rest of it empty, which is no colour a camera sends (both colour planes 0: bright green)."""
    if getattr(frame, "is_corrupt", False):
        return True
    if not frame.format.name.startswith("yuv"):
        return False
    for plane in list(frame.planes)[1:3]:
        row = bytes(plane)[(plane.height - 1) * plane.line_size:][:plane.width]
        if sum(v < 8 for v in row) < len(row) / 4:
            return False
    return True


def _read(url: str, stop: threading.Event, taken: list[float], give) -> None:
    """The reader's thread: key frames as JPEG to `give`, None at the end. It ends when told to, when the stream
    does, or when nobody has taken a picture for a while (`taken`: when the last one was)."""
    try:
        import av
        with av.open(url, options={"rtsp_transport": "tcp"} if url.startswith("rtsp") else {}, timeout=SILENT) as box:
            video = box.streams.video[0]
            video.codec_context.skip_frame = "NONKEY"
            last = 0.0
            for packet in box.demux(video):
                if stop.is_set() or time.monotonic() - taken[0] > 2 * SILENT:
                    break
                if not packet.is_keyframe:
                    continue
                for frame in packet.decode():
                    if damaged(frame) or (last and time.monotonic() - last < APART):
                        continue
                    last = time.monotonic()
                    out = io.BytesIO()
                    frame.to_image().save(out, "JPEG", quality=85)
                    give(out.getvalue())
    except Exception as e:      # no such stream, cut off, no decoder: the reader sees that it ended
        log.warning("live stream: %s", type(e).__name__)
    finally:
        give(None)


async def frames(url: str) -> AsyncIterator[bytes]:
    """The stream's pictures as they come, the newest only (a slow reader skips some). Use it with
    contextlib.aclosing: closing it closes the stream, and waits until it is closed."""
    loop, queue = asyncio.get_running_loop(), asyncio.Queue()
    stop, taken = threading.Event(), [time.monotonic()]

    def give(data: bytes | None) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, data)
        except RuntimeError:        # the loop is gone: so is the reader
            stop.set()
    reader = loop.run_in_executor(None, _read, url, stop, taken, give)
    try:
        while True:
            try:
                async with asyncio.timeout(2 * SILENT):
                    data = await queue.get()
            except TimeoutError:
                return
            while not queue.empty() and data is not None:
                data = queue.get_nowait()
            if data is None:
                return
            taken[0] = time.monotonic()
            yield data
    finally:
        stop.set()
        _, left = await asyncio.wait([reader], timeout=CLOSING)
        if left:
            log.warning("live stream: still not closed after %d s", CLOSING)
