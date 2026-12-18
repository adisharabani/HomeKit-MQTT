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
