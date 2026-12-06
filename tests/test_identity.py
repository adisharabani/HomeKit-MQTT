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
