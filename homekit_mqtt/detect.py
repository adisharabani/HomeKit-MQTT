"""What is in a camera picture: people, vehicles and pets, found by a small object detector that runs here
(YOLOX-nano, models/yolox_nano.onnx, Apache-2.0, from github.com/Megvii-BaseDetection/YOLOX; about 0.2 s a picture
on a Raspberry Pi 5, no cloud).

Comparing pictures (camscore.py) cannot tell a person from the sun: a shadow's edge that moved, a sun patch on a
wall, a cloud, the switch to night vision all change a picture as much as someone walking in does. A detector
looks at one picture and says what it shows, whatever the light. A camera with "detect" on in its settings gets
its clean alerts from this instead (camscore.Scores.update).

    found(file) -> [[what, confidence, x, y, w, h], …]     the box's middle and size, 0–1 of the picture
    hit(found, before, zone, least) -> "person 0.86" | ""   does it count: see there

Needs numpy and onnxruntime; without them (or the model) ready() is False and the camera goes by the change
scores as before."""

from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger("homekit_mqtt.detect")

MODEL = os.path.join(os.path.dirname(__file__), "models", "yolox_nano.onnx")
SIZE = 416
WHAT = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 5: "bus", 7: "truck", 15: "cat", 16: "dog"}   # of COCO's 80
NOTED = 0.25             # found() keeps what is at least this sure (so a threshold can change without looking again)
SAME_MOVE, SAME_SIZE = 0.04, 0.3    # hit(): a vehicle or pet "was there before": its middle within this, its size too
CW, CH = 20, 15          # the zone's cells (camscore)

_lock = threading.Lock()
_session = None
_failed = False
_grid = None


def least(sensitivity: float) -> float:
    """How sure the detector must be for a camera's sensitivity (1–10): 0.55 at 5, 0.6 at 4, 0.75 at 1, 0.3 at 10.
    (At the gate, two days of pictures: sun patches and shadows got 0.5 at most, every real person 0.6 or more.)"""
    return round(max(0.3, min(0.75, 0.55 + (5 - float(sensitivity)) * 0.05)), 2)


def ready() -> bool:
    """Is there a detector (numpy, onnxruntime and the model)? Loaded on the first call; a failure is said once."""
    global _session, _failed, _grid
    if _session is not None or _failed:
        return _session is not None
    with _lock:
        if _session is not None or _failed:
            return _session is not None
        try:
            import numpy as np
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.intra_op_num_threads, opts.inter_op_num_threads = 2, 1     # (leave the Pi's other cores alone)
            opts.log_severity_level = 3
            session = ort.InferenceSession(MODEL, sess_options=opts, providers=["CPUExecutionProvider"])
            grids, strides = [], []
            for s in (8, 16, 32):
                n = SIZE // s
                yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
                grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
                strides.append(np.full((n * n, 1), s))
            _grid = (np.concatenate(grids), np.concatenate(strides))
            _session = session
        except Exception as e:
            _failed = True
            log.warning("no object detector (%s): cameras go by their change scores", e)
    return _session is not None


def _iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a[0] - a[2] / 2, a[1] - a[3] / 2, a[0] + a[2] / 2, a[1] + a[3] / 2
    bx1, by1, bx2, by2 = b[0] - b[2] / 2, b[1] - b[3] / 2, b[0] + b[2] / 2, b[1] + b[3] / 2
    w, h = min(ax2, bx2) - max(ax1, bx1), min(ay2, by2) - max(ay1, by1)
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / (a[2] * a[3] + b[2] * b[3] - w * h)


def found(file: str) -> list[list] | None:
    """What the picture shows: [[what, confidence, x, y, w, h], …], the surest first. None: no detector, or not a
    picture."""
    if not ready():
        return None
    try:
        import numpy as np
        from PIL import Image
        with Image.open(file) as im:
            im.draft("RGB", (SIZE * 2, SIZE * 2))
            im = im.convert("RGB")
            w, h = im.size
            r = min(SIZE / w, SIZE / h)
            nw, nh = max(1, int(w * r)), max(1, int(h * r))
            small = np.asarray(im.resize((nw, nh), Image.BILINEAR), dtype=np.float32)
        canvas = np.full((SIZE, SIZE, 3), 114, np.float32)
        canvas[:nh, :nw] = small[:, :, ::-1]                    # (the model was taught on BGR, 0–255)
        with _lock:
            out = _session.run(None, {_session.get_inputs()[0].name: canvas.transpose(2, 0, 1)[None]})[0][0]
        grid, stride = _grid
        xy, wh = (out[:, :2] + grid) * stride, np.exp(out[:, 2:4]) * stride
        conf = out[:, 4:5] * out[:, 5:]
        got = []
        for c, what in WHAT.items():
            idx = np.where(conf[:, c] >= NOTED)[0]
            kept = []
            for i in idx[np.argsort(-conf[idx, c])]:
                box = [float(xy[i, 0] / nw), float(xy[i, 1] / nh), float(wh[i, 0] / nw), float(wh[i, 1] / nh)]
                if all(_iou(box, k[2:]) < 0.5 for k in kept):
                    kept.append([what, round(float(conf[i, c]), 2)] + [round(v, 3) for v in box])
            got += kept
        return sorted(got, key=lambda d: -d[1])
    except Exception as e:
        log.debug("%s: not looked at (%s)", file, e)
        return None


def _inside(d: list, zone: list[bool] | None) -> bool:
    """Is it in the zone: where it stands (the middle of its box's lower edge)."""
    if not zone:
        return True
    x, y = min(0.999, max(0.0, d[2])), min(0.999, max(0.0, d[3] + d[5] / 2))
    return zone[int(y * CH) * CW + int(x * CW)]


WEAK, UPRIGHT = 0.25, 1.5   # a person the detector is up to WEAK less sure of than `least` still counts when the
                            # box is upright (this many times as high as wide, in a 16:9 picture) and the picture changed


def hit(now: list[list] | None, before: list[list] | None, zone: list[bool] | None, least: float,
        changed: bool = False) -> str:
    """Does what the picture shows make an alert? "" or what does ("person 0.86").

    `changed`: the picture also differs from the one before it, at least a little (the change score). Someone at
    the edge of the picture or in infrared light gets 0.35–0.5 (Tal walking in at dusk, 0.38, 23 Dec 2026), which
    alone is what a sun patch gets. Told apart on two days of the gate's pictures: the sun patches and the blobs
    are wide (0.45 × 0.54 of the picture, half the frame), someone walking is upright; and a changed picture with it.

    A person in the zone always does (someone waiting at the gate stands still). A vehicle or a pet only when it
    wasn't just there in the picture before this one (`before`: a parked car is in every picture; None, nothing
    to tell by: it doesn't count)."""
    for what, conf, *box in now or []:
        if what == "person" and changed and least - WEAK <= conf < least and len(box) >= 4 and box[2] > 0 \
                and box[3] * 9 >= UPRIGHT * box[2] * 16 and _inside([what, conf, *box], zone):
            return f"{what} {conf} (upright, and the picture changed)"
        if conf < least or not _inside([what, conf, *box], zone):
            continue
        if what == "person":
            return f"{what} {conf}"
        if before is None:
            continue
        if not any(b[0] == what and abs(b[2] - box[0]) <= SAME_MOVE and abs(b[3] - box[1]) <= SAME_MOVE
                   and abs(b[4] - box[2]) <= SAME_SIZE * box[2] and abs(b[5] - box[3]) <= SAME_SIZE * box[3]
                   for b in before):
            return f"{what} {conf}"
    return ""
