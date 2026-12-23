"""Cameras judged by what their pictures show (detect.py), not by how they changed."""
import json
import os
import time

from homekit_mqtt import camscore, detect
from tests.test_snapshots import _scene, _snaps

PERSON = ["person", 0.86, 0.7, 0.6, 0.1, 0.4]
SHADOW = ["person", 0.45, 0.2, 0.6, 0.4, 0.5]          # a sun patch that looks a little like someone
CAR = ["car", 0.9, 0.5, 0.6, 0.2, 0.2]


def test_what_counts():
    left = camscore.zone_cells([[0, 0], [0.5, 0], [0.5, 1], [0, 1]])
    assert detect.least(5) == 0.55 and detect.least(4) == 0.6 and detect.least(1) == 0.75 and detect.least(10) == 0.3
    assert detect.hit([PERSON], None, None, 0.6) == "person 0.86"            # a person always counts
    assert detect.hit([SHADOW], None, None, 0.6) == ""                       # not sure enough
    assert detect.hit([PERSON], None, left, 0.6) == ""                       # standing outside the zone
    assert detect.hit([["person", 0.9, 0.45, 0.2, 0.3, 0.5]], None, left, 0.6)      # (where the feet are)
    assert detect.hit([CAR], None, None, 0.6) == ""                          # a vehicle: nothing to tell by
    assert detect.hit([CAR], [], None, 0.6) == "car 0.9"                     # it wasn't there a moment ago
    assert detect.hit([CAR], [["car", 0.3, 0.51, 0.6, 0.21, 0.2]], None, 0.6) == ""         # parked: there before
    assert detect.hit([CAR], [["car", 0.9, 0.3, 0.6, 0.2, 0.2]], None, 0.6) == "car 0.9"    # it moved
    assert detect.hit([SHADOW, CAR, PERSON], [CAR], None, 0.6) == "person 0.86"


def _pictures(tmp_path, cam, shots):
    """Pictures of now, 2 s apart: [(person in the scene?, n)]."""
    day, now = time.strftime("%Y-%m-%d"), time.time() - 60
    folder = os.path.join(tmp_path, *cam.split("/"), day)
    os.makedirs(folder, exist_ok=True)
    names = []
    for i, person in enumerate(shots):
        names.append(time.strftime("%H%M%S", time.localtime(now + 2 * i)) + "-motion.jpg")
        open(os.path.join(folder, names[-1]), "wb").write(_scene(person, i))
    return day, names


def test_a_detecting_camera_is_judged_by_what_its_pictures_show(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "ready", lambda: True)
    s, _, _ = _snaps(tmp_path)
    cam = "Home/Doorbell Cam"
    s.set_settings(cam, {"detect": True, "sensitivity": 4})
    assert s.settings(cam)["detect"] is True
    # 1: the light changed (the comparison says "real"), nobody there; 2: someone standing still (no change at all)
    day, names = _pictures(tmp_path, cam, [False, True, True, False])
    looked = []
    finds = {names[0]: [], names[1]: [SHADOW], names[2]: [PERSON], names[3]: []}
    s.scores.found = lambda f: (looked.append(f), finds[os.path.basename(f)])[1]
    assert s.scores.update(cam) == 4
    v = [s.scores.verdict(cam, day, n) for n in names]
    assert [x[1] for x in v] == [False, False, True, False]          # only the person, change or not
    assert v[0] == (None, False, True)                               # the first picture ever is judged too
    saved = json.load(open(os.path.join(tmp_path, "Home", "Doorbell Cam", day + ".scores.json")))
    assert saved["seen"][names[1]] == [True, [SHADOW]] and saved["seen"][names[2]] == [False, [PERSON]]
    assert all(len(x) == 2 for x in saved["scores"].values())        # (what Jarvis reads keeps its shape)
    # more sensitive: scored again from what was found, without looking again
    n = len(looked)
    s.set_settings(cam, {"sensitivity": 8})
    assert s.scores.update(cam) == 4 and len(looked) == n
    assert [s.scores.verdict(cam, day, x)[1] for x in names] == [False, True, True, False]


def test_without_a_detector_the_change_score_judges(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "ready", lambda: False)
    s, _, _ = _snaps(tmp_path)
    cam = "Home/Doorbell Cam"
    s.set_settings(cam, {"detect": True})
    day, names = _pictures(tmp_path, cam, [False, True])
    s.scores.update(cam)
    assert s.scores.verdict(cam, day, names[1])[1] is True and s.scores.verdict(cam, day, names[0])[2] is False


def test_the_model_runs_when_it_is_here(tmp_path):
    import pytest
    pytest.importorskip("onnxruntime")
    f = str(tmp_path / "a.jpg")
    open(f, "wb").write(_scene(False))
    assert detect.ready() and detect.found(f) == []                  # grey boxes: nothing it knows
    assert detect.found(str(tmp_path / "none.jpg")) is None


def test_a_less_sure_person_counts_when_upright_and_the_picture_changed_too():
    tal = ["person", 0.38, 0.768, 0.743, 0.093, 0.497]             # the gate, 23 Dec 2026 17:53, infrared, at the edge
    assert detect.hit([tal], None, None, 0.6) == ""                 # alone: what a shadow gets
    assert detect.hit([tal], None, None, 0.6, changed=True).startswith("person 0.38")
    assert detect.hit([["person", 0.3, 0.5, 0.5, 0.1, 0.5]], None, None, 0.6, changed=True) == ""      # too unsure
    assert detect.hit([["person", 0.35, 0.3, 0.6, 0.452, 0.541]], None, None, 0.6, changed=True) == ""  # a sun patch: wide
    assert detect.hit([["person", 0.4, 0.5, 0.5, 0.5, 0.986]], None, None, 0.6, changed=True) == ""     # half the frame
    assert detect.hit([SHADOW], None, None, 0.6, changed=True) == ""
    assert detect.hit([["car", 0.4, 0.5, 0.5, 0.1, 0.4]], [], None, 0.6, changed=True) == ""            # people only
