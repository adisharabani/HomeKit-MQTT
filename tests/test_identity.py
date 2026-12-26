import json
import os

import pytest

from homekit_mqtt import identity as I

PRIV = "11" * 32
PUB = I.public_of(PRIV)
ACC = "ab" * 32


def test_json_formats():
    a = I.parse(json.dumps({"controllers": [{"iOSPairingId": "AA-BB", "iOSDeviceLTSK": PRIV, "iOSDeviceLTPK": PUB}],
                            "accessories": {"AA:BB:CC:DD:EE:01": ACC}}))
    assert a.controllers[0].public == PUB and a.accessories == {"aa:bb:cc:dd:ee:01": ACC}
    assert a.raw_id("aa:bb:cc:dd:ee:01") == "AA:BB:CC:DD:EE:01"
    b = I.parse(json.dumps({"BE:54": {"AccessoryPairingID": "BE:54", "AccessoryLTPK": ACC, "iOSPairingId": "x",
                                      "iOSDeviceLTSK": PRIV, "Connection": "IP"}}))
    assert b.controllers[0].public == PUB and b.accessories == {"be:54": ACC}
    assert I.parse(a.to_json()).accessories == a.accessories


def test_text_export_either_half_order():
    for both in (PUB + PRIV, PRIV + PUB):
        text = (f"HomeKit Pairing Identity (com.apple.hap.pairing)\nAccount: AA-BB\nKey: {both}\n\n"
                f"Paired HomeKit Accessory (com.apple.hap.pairing)\nAccount: BE:54\nKey: {ACC}\n")
        ident = I.parse(text)
        assert ident.controllers[0].private == PRIV and ident.accessories == {"be:54": ACC}


def test_csv():
    text = f'Account,Password,App / Group\nAA-BB,{PUB + PRIV},com.apple.hap.pairing\nBE:54,{ACC},com.apple.hap.pairing\n'
    ident = I.parse(text)
    assert ident.controllers[0].pairing_id == "AA-BB" and "be:54" in ident.accessories


def test_rejects_and_never_leaks():
    bad = json.dumps({"controllers": [{"iOSPairingId": "x", "iOSDeviceLTSK": PRIV, "iOSDeviceLTPK": ACC}], "accessories": {}})
    with pytest.raises(I.IdentityError) as e:
        I.parse(bad)
    assert PRIV not in str(e.value)
    with pytest.raises(I.IdentityError):
        I.parse("{}")
    with pytest.raises(I.IdentityError):
        I.parse("hello")
    assert PRIV not in repr(I.parse(json.dumps({"controllers": [{"iOSPairingId": "x", "iOSDeviceLTSK": PRIV}], "accessories": {}})))


def test_file_permissions(tmp_path):
    p = tmp_path / "id.json"
    I.save(I.Identity([I.new_controller("me")], {"aa": ACC}, {"aa": "AA"}), str(p))
    assert os.stat(p).st_mode & 0o777 == 0o600
    assert I.load(str(p)).raw_id("aa") == "AA"
    os.chmod(p, 0o644)
    with pytest.raises(I.IdentityError):
        I.load(str(p))


def _hb_file(folder, ident, clients, pub=ACC):
    data = {"displayName": "Ninja Grill B6E0", "signSk": "cd" * 64, "signPk": pub, "pairedClients": clients,
            "pairedClientsPermission": {k: 1 for k in clients}}
    (folder / f"AccessoryInfo.{ident}.json").write_text(json.dumps(data))


def test_homebridge_bridges_we_are_paired_with(tmp_path):
    ident = I.Identity([I.Controller("AA-BB", PUB, PRIV)], {"0e:0b:5b:f4:e3:f8": "cc" * 32},
                       {"0e:0b:5b:f4:e3:f8": "0E:0B:5B:F4:E3:F8"})
    _hb_file(tmp_path, "0EB265CBFE52", {"AA-BB": PUB.upper(), "OTHER": "ee" * 32})   # ours: taken
    _hb_file(tmp_path, "0E1314A44CBD", {})                                             # not paired: left out
    _hb_file(tmp_path, "0E8135F70BCA", {"AA-BB": "ee" * 32})                           # our id, another key: left out
    _hb_file(tmp_path, "0E0B5BF4E3F8", {"AA-BB": PUB}, pub="dd" * 32)                  # known, differs: the file wins
    (tmp_path / "AccessoryInfo.0E2C7F3CC5A1.json").write_text("{broken")               # unreadable: skipped
    added, differ = I.add_homebridge(ident, [str(tmp_path)])
    assert added == ["0E:B2:65:CB:FE:52"] and differ == ["0E:0B:5B:F4:E3:F8"]
    assert ident.accessories["0e:b2:65:cb:fe:52"] == ACC and ident.raw_id("0e:b2:65:cb:fe:52") == "0E:B2:65:CB:FE:52"
    assert ident.accessories["0e:0b:5b:f4:e3:f8"] == "cc" * 32
    assert "cd" * 32 not in ident.to_json()                                            # never the bridge's private key
    assert I.add_homebridge(ident, [str(tmp_path)]) == ([], ["0E:0B:5B:F4:E3:F8"])     # nothing new the second time
    assert I.add_homebridge(ident, [str(tmp_path / "missing")]) == ([], [])


def test_paired_accessory_without_a_key_reads_homebridge_again(tmp_path, caplog):
    from types import SimpleNamespace as NS
    from homekit_mqtt import config, hap
    cfg = config.parse({"homebridge": str(tmp_path), "skip": ["0E:00:00:00:00:09"]})
    ident = I.Identity([I.Controller("AA-BB", PUB, PRIV)], {}, {})
    home = hap.Home(ident, cfg, on_listing=None, on_values=None, on_reachable=None)
    grill, stray, skipped = "0e:b2:65:cb:fe:52", "0e:00:00:00:00:01", "0e:00:00:00:00:09"
    calls = []
    real = hap.add_homebridge
    hap.add_homebridge = lambda i, d, p: calls.append(1) or real(i, d, p)
    try:
        dev = lambda sf: NS(name="Ninja Grill B6E0", model="homebridge", status_flags=sf)
        home.check_unkeyed({grill: dev(1)}, 0)                  # not in Home yet: nothing to read
        assert calls == []
        home.check_unkeyed({grill: dev(0), skipped: dev(0)}, 10)   # just paired, Homebridge hasn't saved it yet
        assert len(calls) == 1 and grill not in ident.accessories
        home.check_unkeyed({grill: dev(0)}, 20)                 # too soon to look again
        assert len(calls) == 1
        _hb_file(tmp_path, "0EB265CBFE52", {"AA-BB": PUB})
        home.check_unkeyed({grill: dev(0)}, 41)                 # retry: found
        assert len(calls) == 2 and ident.accessories[grill] == ACC
        home.check_unkeyed({grill: dev(0), stray: dev(0)}, 50)  # a paired stranger: one read, then retries …
        for t in range(60, 400, 5):
            home.check_unkeyed({grill: dev(0), stray: dev(0)}, t)
        assert 3 < len(calls) < 15                              # … every 30 s, and none after 5 minutes
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1 and stray in warnings[0] and "Homebridge" in warnings[0]
    finally:
        hap.add_homebridge = real


def test_key_helper_passes_on_only_the_public_part(tmp_path):
    import subprocess, sys
    from homekit_mqtt import hbkeys
    _hb_file(tmp_path, "0EB265CBFE52", {"AA-BB": PUB.upper()})
    _hb_file(tmp_path, "0E8135F70BCA", {"AA-BB": PUB}, pub="cd" * 64)          # a private key in the wrong place
    (tmp_path / "AccessoryInfo.0E2C7F3CC5A1.json").write_text('{"signSk": "' + "cd" * 64)
    out = subprocess.run([sys.executable, "-I", hbkeys.__file__, str(tmp_path)], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == {
        "bridges": {"0EB265CBFE52": {"signPk": ACC, "pairedClients": {"AA-BB": PUB}}},
        "problems": ["AccessoryInfo.0E2C7F3CC5A1.json: not understood", "AccessoryInfo.0E8135F70BCA.json: not understood"]}
    assert "cdcd" not in out.stdout + out.stderr


def test_keys_through_the_helpers_socket(tmp_path):
    import socket, threading
    from homekit_mqtt import hbkeys
    _hb_file(tmp_path, "0EB265CBFE52", {"AA-BB": PUB})
    path = str(tmp_path / "keys.sock")
    ident = I.Identity([I.Controller("AA-BB", PUB, PRIV)], {}, {})
    problems = []
    assert I.add_homebridge(ident, [path], problems) == ([], [])                  # the helper isn't there
    assert len(problems) == 1 and path in problems[0]
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen()

    def serve():
        c, _ = srv.accept()
        with c:
            c.sendall(json.dumps(hbkeys.read(str(tmp_path))).encode())
    t = threading.Thread(target=serve)
    t.start()
    problems = []
    assert I.add_homebridge(ident, [path], problems) == (["0E:B2:65:CB:FE:52"], []) and problems == []
    t.join()
    srv.close()


def test_unreadable_pairing_file_is_said_so(tmp_path, monkeypatch, caplog):
    import builtins
    from types import SimpleNamespace as NS
    from homekit_mqtt import config, hap
    _hb_file(tmp_path, "0EB265CBFE52", {"AA-BB": PUB})
    real = builtins.open

    def refuse(p, *a, **k):
        if "AccessoryInfo" in str(p):
            raise PermissionError(13, "Permission denied")
        return real(p, *a, **k)
    monkeypatch.setattr(builtins, "open", refuse)
    home = hap.Home(I.Identity([I.Controller("AA-BB", PUB, PRIV)], {}, {}), config.parse({"homebridge": str(tmp_path)}),
                    on_listing=None, on_values=None, on_reachable=None)
    grill = {"0e:b2:65:cb:fe:52": NS(name="Ninja Grill", model="homebridge", status_flags=0)}
    home.check_unkeyed(grill, 0)
    home.check_unkeyed(grill, 400)
    assert "AccessoryInfo.0EB265CBFE52.json: permission denied" in caplog.text
