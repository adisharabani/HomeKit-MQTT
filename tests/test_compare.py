import json

from homekit_mqtt.compare import compare, render, same_value


def _feed(prefix, extra=None, drop=None, values=None):
    chars = {"C1": ("Kitchen/Light/Power State", "Power State", "bool", True),
             "C2": ("Kitchen/Light/Brightness", "Brightness", "int", True),
             "C3": ("Hall/Sensor/Current Temperature", "Current Temperature", "float", False),
             "C4": ("Hall/Bell/Programmable Switch Event", "Programmable Switch Event", "uint8", False)}
    chars.update(extra or {})
    for k in drop or []:
        chars.pop(k)
    s = {"rooms": [{"id": "R1", "name": "Kitchen"}, {"id": "R2", "name": "Hall"}],
         "accessories": [{"id": "A1", "room_id": "R1", "name": "Light"}, {"id": "A2", "room_id": "R2", "name": "Sensor"}],
         "services": [], "scenes": [{"id": "S", "name": "Night"}] if prefix == "homekit/" else [],
         "characteristics": [{"id": k, "topic": prefix + t, "type": ty, "format": f, "writable": w} for k, (t, ty, f, w) in chars.items()]}
    feed = {"$structure": json.dumps(s), "$status": "online", "Kitchen/Light/$reachable": "1",
            "Kitchen/Light/Power State": "1", "Kitchen/Light/Brightness": "40", "Hall/Sensor/Current Temperature": "21.5",
            "Hall/Bell/Programmable Switch Event": "0"}
    feed.update(values or {})
    return feed


def test_same_value():
    assert same_value("1", "1.0") and same_value("true", "1") and same_value("21.5", "21.53")
    assert not same_value("21.5", "21.7") and same_value("21.5", "22", step=0.5) and not same_value("on", "off")


def test_identical_feeds():
    r = compare(_feed("pikit/"), _feed("homekit/"), "pikit/", "homekit/")
    assert r["characteristics"]["both"] == 4 and r["values"]["same"] == 3 and not r["values"]["differ"]
    assert r["scenes"]["only_theirs"] == ["Night"] and r["reachable"] == {"ours": 1, "theirs": 1, "only_ours": [], "only_theirs": [], "same": 1, "differ": []}
    assert "values equal: 3    different: 0" in render(r, "pikit", "homekit")


def test_differences_are_named():
    ours = _feed("pikit/", extra={"C9": ("Bath/HomePod/Current Temperature", "Current Temperature", "float", False),
                                  "C2": ("Kitchen/Light/Level", "Brightness", "int", True)}, drop=["C3"],
                 values={"Kitchen/Light/Power State": "0", "Kitchen/Light/Level": "40", "Kitchen/Light/$reachable": "0",
                         "Hall/Bell/Programmable Switch Event": "2"})
    r = compare(ours, _feed("homekit/"), "pikit/", "homekit/")
    c = r["characteristics"]
    assert c["only_ours"] == ["Bath/HomePod/Current Temperature"] and c["only_theirs"] == ["Hall/Sensor/Current Temperature"]
    assert c["topic_differs"] == ["Kitchen/Light/Level  ≠  Kitchen/Light/Brightness"]
    assert r["values"]["differ"] == ["Kitchen/Light/Power State: ours 0  theirs 1"] and r["values"]["same"] == 1
    assert r["reachable"]["differ"] == ["Kitchen/Light: ours 0  theirs 1"]
    text = render(r, "pikit", "homekit")
    assert "values only in pikit: 1" in text and "same id, different topic: 1" in text


def test_no_structure():
    r = compare({}, _feed("homekit/"), "pikit/", "homekit/")
    assert r["have_structures"] is False and "no $structure" in render(r, "pikit", "homekit")
