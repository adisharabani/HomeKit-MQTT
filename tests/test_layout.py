import pytest

from homekit_mqtt import layout as L
from tests.support import listing, other_structure


def _accs():
    return L.parse_accessories("AA:BB", listing())


def test_parse_drops_bridge_info_and_binary():
    accs = _accs()
    assert [a.name for a in accs] == ["Kitchen Light", "Pool Cover", "Doorbell", "HomePodSensor 123456"]
    light = accs[0]
    assert (light.pairing, light.serial, light.manufacturer) == ("aa:bb", "light188", "Acme")
    assert [(c.type, c.format, c.writable, c.events) for c in light.chars] == [
        ("Power State", "bool", True, True), ("Brightness", "int", True, True)]
    assert [c.type for c in accs[3].chars] == ["Current Temperature", "Current Relative Humidity"]   # no tlv8


def test_default_layout_names_and_stable_ids():
    accs, lay = _accs(), L.empty_layout()
    assert L.apply_layout(accs, lay, "Home") is True
    assert accs[0].chars[0].topic == "Home/Kitchen Light/Power State"
    cover = {c.topic for c in accs[1].chars}
    assert cover == {"Home/Pool Cover/Lock Mechanism Current State", "Home/Pool Cover/Lock Mechanism Target State",
                     "Home/Pool Cover/Switch Power State", "Home/Pool Cover/Light Power State"}
    ids = [c.id for a in accs for c in a.chars]
    assert len(set(ids)) == len(ids)
    again = _accs()
    assert L.apply_layout(again, lay, "Home") is False            # nothing new the second time
    assert [c.id for a in again for c in a.chars] == ids
    fresh = _accs()
    L.apply_layout(fresh, L.empty_layout(), "Home")               # and the same ids with no file at all
    assert [c.id for a in fresh for c in a.chars] == ids


def test_edit_room_and_name_in_layout():
    accs, lay = _accs(), L.empty_layout()
    L.apply_layout(accs, lay, "Home")
    lay["accessories"]["aa:bb/5"].update(name="Bathroom HomePod", room="Bathroom")
    accs = _accs()
    L.apply_layout(accs, lay, "Home")
    assert accs[3].chars[0].topic == "Bathroom/Bathroom HomePod/Current Temperature"
    s = L.structure(accs, {}, "homekit/")
    assert {"Bathroom", "Home"} == {r["name"] for r in s["rooms"]}
    pod = next(a for a in s["accessories"] if a["name"] == "Bathroom HomePod")
    assert pod["model"] == "HomePod" and pod["serial_number"] == "H6"
    temp = next(c for c in s["characteristics"] if c["type"] == "Current Temperature")
    assert temp["topic"] == "homekit/Bathroom/Bathroom HomePod/Current Temperature" and temp["units"] == "celsius"
    assert temp["writable"] is False


def test_adopt_carries_ids_rooms_names_topics():
    accs = _accs()
    lay, report = L.adopt(accs, other_structure())
    L.apply_layout(accs, lay, "Home")
    by_id = {c.id: c for a in accs for c in a.chars}
    assert by_id["C-ON"].topic == "Kitchen/Kitchen Ceiling/Power State"          # renamed in the Home app
    assert by_id["C-LT"].topic == "Pool/Pool Cover/Lock Lock Mechanism Target State"
    assert by_id["C-SW"].topic == "Pool/Pool Cover/Switch Power State" and by_id["C-SW"].iid == 22
    assert by_id["C-SW2"].topic == "Pool/Pool Cover/Light Power State" and by_id["C-SW2"].iid == 32
    assert by_id["C-BELL"].topic == "Entrance/Doorbell/Programmable Switch Event"
    assert accs[0].id == "A-LIGHT" and accs[0].room_id == "R-K" and accs[0].services[0].id == "S-LIGHT"
    assert report["accessories"] == 3 and report["characteristics"] == 7
    assert len(report["new"]) == 1 and "HomePodSensor" in report["new"][0]
    assert len(report["missing"]) == 1 and "Old Lamp" in report["missing"][0]
    assert accs[3].room == "Home" and lay["scenes"] == {"Good Night": "SC-1"}
    assert not report["unmatched_services"] and not report["unmatched_characteristics"]


def test_adopt_survives_unknown_type_names():
    other = other_structure()
    for s in other["services"]:
        if s["id"] == "S-LIGHT":
            s["type"] = "Light Bulb (odd spelling)"
    for c in other["characteristics"]:
        if c["id"] == "C-ON":
            c["type"] = "On/Off"
    accs = _accs()
    lay, report = L.adopt(accs, other)
    L.apply_layout(accs, lay, "Home")
    assert {c.id for c in accs[0].chars} == {"C-ON", "C-BRI"}


def test_values():
    c = L.Char("p", 1, 2, "25", "Power State", format="bool", writable=True)
    assert L.encode(True, c) == "1" and L.encode(0, c) == "0" and L.encode(None) is None
    assert L.encode(21.299999237060547) == "21.3" and L.encode(48.0) == "48" and L.encode("x") == "x"
    assert L.decode("on", c) is True and L.decode("0", c) is False
    with pytest.raises(ValueError):
        L.decode("maybe", c)
    n = L.Char("p", 1, 3, "8", "Brightness", format="int", min=0, max=100)
    assert L.decode("40", n) == 40 and L.decode("40.0", n) == 40
    for bad in ("101", "-1", "4.5", "x"):
        with pytest.raises(ValueError):
            L.decode(bad, n)
    f = L.Char("p", 1, 4, "35", "Target Temperature", format="float", min=10, max=38)
    assert L.decode("21.5", f) == 21.5


def test_adopt_same_model_by_longest_fitting_name_and_custom_services():
    from tests.support import info, t
    tv = lambda aid, name: {"aid": aid, "services": [info(1, name, "Default-Serial", "Samsung", "Default-Model"), {
        "iid": 10, "type": t("D8"), "characteristics": [{"iid": 11, "type": t("B0"), "perms": ["pr", "pw", "ev"], "format": "uint8", "value": 0}]},
        {"iid": 20, "type": "E863F007-079E-48FF-8F27-9C2605A29F52", "characteristics": [
            {"iid": 21, "type": "E863F11A-079E-48FF-8F27-9C2605A29F52", "perms": ["pr"], "format": "uint32", "value": 5}]}]}
    accs = L.parse_accessories("tv", [tv(1, "Bedroom TV 1A2B"), tv(2, "Living Room TV 3C4D")])
    assert accs[0].services[1].type == "Custom" and accs[0].services[1].chars[0].type == "Custom"
    other = {"rooms": [{"id": "RP", "name": "Bedroom"}, {"id": "RF", "name": "Living Room"}],
             "accessories": [{"id": "A-P", "room_id": "RP", "name": "TV", "manufacturer": "Samsung", "model": "Default-Model", "serial_number": "Default-Serial"},
                             {"id": "A-F", "room_id": "RF", "name": "Living Room TV", "manufacturer": "Samsung", "model": "Default-Model", "serial_number": "Default-Serial"}],
             "services": [{"id": "S-PI", "accessory_id": "A-P", "type": "Accessory Information Service", "name": "TV"},
                          {"id": "S-P", "accessory_id": "A-P", "type": "Television", "name": "TV"},
                          {"id": "S-PC", "accessory_id": "A-P", "type": "Custom", "name": "TV"},
                          {"id": "S-F", "accessory_id": "A-F", "type": "Television", "name": "Living Room TV"}],
             "characteristics": [{"id": "C-P", "service_id": "S-P", "topic": "homekit/Bedroom/TV/Active", "type": "Active", "format": "uint8", "writable": True},
                                 {"id": "C-PC", "service_id": "S-PC", "topic": "homekit/Bedroom/TV/Custom", "type": "Custom", "format": "uint32", "writable": False},
                                 {"id": "C-F", "service_id": "S-F", "topic": "homekit/Living Room/Living Room TV/Active", "type": "Active", "format": "uint8", "writable": True}]}
    lay, report = L.adopt(accs, other)
    L.apply_layout(accs, lay, "Home")
    assert accs[0].id == "A-P" and accs[1].id == "A-F" and not report["new"] and not report["missing"]
    assert {c.id for c in accs[0].chars} == {"C-P", "C-PC"}
    assert report["unmatched_services"] == ["Living Room/Living Room TV: ours 'Custom' has no counterpart"]


def test_adopt_mirror_skips_extras_and_takes_their_type_names():
    other = other_structure()
    other["characteristics"] = [c for c in other["characteristics"] if c["id"] != "C-BRI"]
    for c in other["characteristics"]:
        if c["id"] == "C-ON":
            c["type"] = "On/Off"
    accs = _accs()
    lay, report = L.adopt(accs, other, extras=False)
    L.apply_layout(accs, lay, "Home")
    assert [(c.id, c.type) for c in accs[0].chars] == [("C-ON", "On/Off")] and report["skipped"] == 1
    assert len(accs[3].chars) == 2                    # the HomePod isn't in the other feed: all of it is kept
    del lay["accessories"]["aa:bb/2"]["characteristics"]["13"]["skip"]
    accs = _accs()
    L.apply_layout(accs, lay, "Home")
    assert len(accs[0].chars) == 2


def test_homepod_takes_its_network_name_and_room():
    assert L.place("Kitchen HomePod", "HomePod", ["Kitchen", "Study"]) == ("Kitchen HomePod", "Kitchen")
    assert L.place("Study", "HomePod", ["Kitchen", "Study"]) == ("Study HomePod", "Study")
    assert L.place("Living Room", "HomePod", ["Living", "Living Room"]) == ("Living Room HomePod", "Living Room")
    assert L.place("BathPod", "HomePod", ["Kitchen"]) == ("BathPod", None)
    lay = L.empty_layout()
    accs = _accs()
    L.apply_layout(accs, lay, "Home")                       # first seen without a network name
    ids = [c.id for c in accs[3].chars]
    lay["rooms"]["Kitchen"] = "ROOM-K"
    accs = _accs()
    accs[3].host = "Kitchen HomePod"
    assert L.apply_layout(accs, lay, "Home") is True
    assert accs[3].path == "Kitchen/Kitchen HomePod" and [c.id for c in accs[3].chars] == ids
    assert accs[3].chars[0].topic == "Kitchen/Kitchen HomePod/Current Temperature"
    accs = _accs()
    accs[3].host = "Kitchen HomePod"
    assert L.apply_layout(accs, lay, "Home") is False
    lay["accessories"][accs[3].key]["name"] = "Mine"        # renamed by hand: stays
    accs = _accs()
    accs[3].host = "Study"
    L.apply_layout(accs, lay, "Home")
    assert accs[3].path == "Kitchen/Mine"
