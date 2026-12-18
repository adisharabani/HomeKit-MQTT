import asyncio
import json

from homekit_mqtt import config, layout as L
from homekit_mqtt.bridge import Feed
from homekit_mqtt.hap import WriteError
from tests.support import listing, other_structure

P = "aa:bb"


def _feed(raw=None, adopted=True):
    raw = dict(raw or {})
    raw.setdefault("mqtt", {"prefix": "homekit"})          # these tests spell topics as homekit/…
    cfg = config.parse(raw)
    accs = L.parse_accessories(P, listing())
    lay = L.adopt(accs, other_structure())[0] if adopted else L.empty_layout()
    sent, writes = [], []

    async def write(pairing, aid, iid, value):
        if value == 99:
            raise WriteError("the accessory refused")
        writes.append((pairing, aid, iid, value))
    feed = Feed(cfg, lay, lambda t, p, r: sent.append((t, p, r)), write)
    feed.listing(P, accs)
    return feed, sent, writes


def test_initial_publish_and_structure():
    feed, sent, _ = _feed()
    d = {t: p for t, p, r in sent}
    assert d["homekit/Kitchen/Kitchen Ceiling/Power State"] == "0"
    assert d["homekit/Kitchen/Kitchen Ceiling/Brightness"] == "40"
    assert d["homekit/Home/HomePodSensor 123456/Current Temperature"] == "21.3"
    assert d["homekit/Kitchen/Kitchen Ceiling/$reachable"] == "1"
    assert "homekit/Entrance/Doorbell/Programmable Switch Event" not in d      # a button has no state to read
    assert all(r for _, _, r in sent)
    s = json.loads(feed.structure_json())
    assert {c["id"] for c in s["characteristics"]} >= {"C-ON", "C-LT", "C-BELL"}
    assert s["scenes"] == []                                                    # none defined in the config


def test_changes_only_and_buttons_every_press():
    feed, sent, _ = _feed()
    sent.clear()
    feed.on_values(P, {(2, 12): False, (2, 13): 40}, live=False)
    assert sent == []
    feed.on_values(P, {(2, 12): True}, live=True)
    assert sent == [("homekit/Kitchen/Kitchen Ceiling/Power State", "1", True)]
    sent.clear()
    feed.on_values(P, {(4, 11): 0}, live=True)
    feed.on_values(P, {(4, 11): 0}, live=True)
    feed.on_values(P, {(4, 11): 0}, live=False)                                 # a read is not a press
    assert sent == [("homekit/Entrance/Doorbell/Programmable Switch Event", "0", True)] * 2


def test_reachable_and_republish():
    feed, sent, _ = _feed()
    sent.clear()
    feed.reachable(P, False)
    assert ("homekit/Pool/Pool Cover/$reachable", "0", True) in sent and len(sent) == 4
    assert "homekit/$structure" not in dict(feed.everything())      # not before the layout has settled
    feed.publish_structure()
    every = dict(feed.everything())
    assert every["homekit/Pool/Pool Cover/$reachable"] == "0" and "homekit/$structure" in every
    feed.reachable(P, False)
    assert len(sent) == 5                                           # the structure; no $reachable twice
    assert every["homekit/Kitchen/Kitchen Ceiling/Brightness"] == "40"


def test_commands():
    feed, sent, writes = _feed()
    sent.clear()

    def run(topic, payload):
        asyncio.run(feed.command(topic, payload))

    run("homekit/Kitchen/Kitchen Ceiling/Power State/set", "1")
    run("homekit/Kitchen/Kitchen Ceiling/Brightness/set", "75")
    assert writes == [(P, 2, 12, True), (P, 2, 13, 75)] and sent == []
    for topic, payload, why in (
            ("homekit/Kitchen/Kitchen Ceiling/Brightness/set", "150", "maximum"),
            ("homekit/Kitchen/Kitchen Ceiling/Brightness/set", "99", "refused"),
            ("homekit/Pool/Pool Cover/Lock Lock Mechanism Current State/set", "0", "can't be changed"),
            ("homekit/Nowhere/Nothing/Power State/set", "1", "no such value")):
        sent.clear()
        run(topic, payload)
        (t, p, retain), = sent
        err = json.loads(p)
        assert t == "homekit/$error" and retain is False and why in err["error"]
        assert err["topic"] == topic[:-4] and err["value"] == payload
    assert len(writes) == 2


def test_read_only_and_scenes():
    feed, sent, writes = _feed({"read_only": True})
    sent.clear()
    asyncio.run(feed.command("homekit/Kitchen/Kitchen Ceiling/Power State/set", "1"))
    assert writes == [] and "read-only" in json.loads(sent[0][1])["error"]

    feed, sent, writes = _feed({"scenes": {"Good Night": {"Kitchen/Kitchen Ceiling/Power State": 0,
                                                          "Pool/Pool Cover/Light Power State": False}}})
    assert json.loads(feed.structure_json())["scenes"] == [{"id": "SC-1", "name": "Good Night"}]   # the adopted id
    asyncio.run(feed.command("homekit/$scenes/Good Night/set", "1"))
    assert writes == [(P, 2, 12, False), (P, 3, 32, False)]
    sent.clear()
    asyncio.run(feed.command("homekit/$scenes/Party/set", "1"))
    assert "no such scene" in json.loads(sent[0][1])["error"]


def test_rename_clears_old_topics():
    feed, sent, _ = _feed()
    feed.layout["accessories"][f"{P}/2"]["name"] = "Kitchen Main"
    sent.clear()
    feed.listing(P, L.parse_accessories(P, listing()))
    d = {t: p for t, p, r in sent}
    assert d["homekit/Kitchen/Kitchen Ceiling/Power State"] is None
    assert d["homekit/Kitchen/Kitchen Ceiling/$reachable"] is None
    assert d["homekit/Kitchen/Kitchen Main/Power State"] == "0"


def test_prefix_and_config_errors():
    import pytest
    feed, sent, _ = _feed({"mqtt": {"prefix": "hap"}}, adopted=False)
    assert any(t == "hap/Home/Kitchen Light/Power State" for t, _, _ in sent)
    for bad in ({"nope": 1}, {"mqtt": {"prefix": "a/#"}}, {"poll": 0}, {"scenes": {"x": {}}}, {"homebridge": 5}, {"homebridge": [""]}):
        with pytest.raises(config.ConfigError):
            config.parse(bad)
    assert config.parse({"homebridge": "/var/lib/homebridge/persist"}).homebridge == ["/var/lib/homebridge/persist"]
    assert config.parse({}).homebridge == []


def test_no_empty_structure_and_remembered_accessories():
    cfg = config.parse({"mqtt": {"prefix": "homekit"}})
    sent = []
    feed = Feed(cfg, L.empty_layout(), lambda t, p, r: sent.append((t, p, r)), None)
    feed.publish_structure()
    assert sent == [] and feed.everything() == []
    # an accessory remembered from the last run, not connected yet: in the layout, unreachable, no values
    feed.listing(P, L.parse_accessories(P, L.without_values(listing())), False)
    feed.publish_structure()
    d = {t: p for t, p, r in sent}
    assert d["homekit/Home/Kitchen Light/$reachable"] == "0"
    assert "homekit/Home/Kitchen Light/Power State" not in d
    assert len(json.loads(d["homekit/$structure"])["accessories"]) == 4


def test_default_prefix_is_pikit():
    assert config.parse({}).mqtt.prefix == "pikit/"


def test_stale_retained_topics():
    feed, sent, _ = _feed()
    held = {"homekit/Kitchen/Kitchen Ceiling/Power State", "homekit/Kitchen/Kitchen Ceiling/$reachable",
            "homekit/Home/Kitchen Light/Power State", "homekit/Home/Kitchen Light/$reachable",
            "homekit/$structure", "homekit/$status", "homekit/Kitchen/Kitchen Ceiling/Power State/set", "other/x"}
    assert feed.stale(held) == ["homekit/Home/Kitchen Light/$reachable", "homekit/Home/Kitchen Light/Power State"]
