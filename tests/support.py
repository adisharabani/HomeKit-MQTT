B = "-0000-1000-8000-0026BB765291"


def t(short):
    return f"{short:0>8}{B}"


def info(iid, name, serial, manufacturer="Acme", model="M1"):
    return {"iid": iid, "type": t("3E"), "characteristics": [
        {"iid": iid + 1, "type": t("23"), "perms": ["pr"], "format": "string", "value": name},
        {"iid": iid + 2, "type": t("20"), "perms": ["pr"], "format": "string", "value": manufacturer},
        {"iid": iid + 3, "type": t("21"), "perms": ["pr"], "format": "string", "value": model},
        {"iid": iid + 4, "type": t("30"), "perms": ["pr"], "format": "string", "value": serial},
        {"iid": iid + 5, "type": t("14"), "perms": ["pw"], "format": "bool"}]}


def listing():
    """A bridge (aid 1), a light, a lock + switch accessory, a doorbell button, a temperature sensor."""
    return [
        {"aid": 1, "services": [info(1, "Bridge", "B1")]},
        {"aid": 2, "services": [info(1, "Kitchen Light", "light188"), {"iid": 10, "type": t("43"), "characteristics": [
            {"iid": 11, "type": t("23"), "perms": ["pr"], "format": "string", "value": "Kitchen Light"},
            {"iid": 12, "type": t("25"), "perms": ["pr", "pw", "ev"], "format": "bool", "value": False},
            {"iid": 13, "type": t("8"), "perms": ["pr", "pw", "ev"], "format": "int", "value": 40, "minValue": 0,
             "maxValue": 100, "minStep": 1, "unit": "percentage"}]}]},
        {"aid": 3, "services": [info(1, "Pool Cover", "pc1"),
                                {"iid": 10, "type": t("45"), "characteristics": [
                                    {"iid": 11, "type": t("23"), "perms": ["pr"], "format": "string", "value": "Lock"},
                                    {"iid": 12, "type": t("1D"), "perms": ["pr", "ev"], "format": "uint8", "value": 1},
                                    {"iid": 13, "type": t("1E"), "perms": ["pr", "pw", "ev"], "format": "uint8", "value": 1,
                                     "minValue": 0, "maxValue": 1}]},
                                {"iid": 20, "type": t("49"), "characteristics": [
                                    {"iid": 21, "type": t("23"), "perms": ["pr"], "format": "string", "value": "Switch"},
                                    {"iid": 22, "type": t("25"), "perms": ["pr", "pw", "ev"], "format": "bool", "value": 0}]},
                                {"iid": 30, "type": t("49"), "characteristics": [
                                    {"iid": 31, "type": t("23"), "perms": ["pr"], "format": "string", "value": "Light"},
                                    {"iid": 32, "type": t("25"), "perms": ["pr", "pw", "ev"], "format": "bool", "value": 1}]}]},
        {"aid": 4, "services": [info(1, "Doorbell", "db1"), {"iid": 10, "type": t("89"), "characteristics": [
            {"iid": 11, "type": t("73"), "perms": ["pr", "ev"], "format": "uint8", "value": None, "minValue": 0, "maxValue": 2}]}]},
        {"aid": 5, "services": [info(1, "HomePodSensor 123456", "H6", "Apple Inc.", "HomePod"),
                                {"iid": 10, "type": t("8A"), "characteristics": [
                                    {"iid": 11, "type": t("11"), "perms": ["pr", "ev"], "format": "float",
                                     "value": 21.299999237060547, "unit": "celsius"}]},
                                {"iid": 20, "type": t("82"), "characteristics": [
                                    {"iid": 21, "type": t("10"), "perms": ["pr", "ev"], "format": "float", "value": 48.0,
                                     "unit": "percentage"},
                                    {"iid": 22, "type": "12345678-AAAA-BBBB-CCCC-1234567890AB", "perms": ["pr"], "format": "tlv8", "value": "AA=="}]}]},
    ]


def other_structure():
    """What a HomeKit app's feed (HomePad) says about the same home, minus the HomePod, plus a ghost."""
    return {
        "rooms": [{"id": "R-K", "name": "Kitchen"}, {"id": "R-P", "name": "Pool"}, {"id": "R-E", "name": "Entrance"}],
        "accessories": [
            {"id": "A-LIGHT", "room_id": "R-K", "name": "Kitchen Ceiling", "manufacturer": "Acme", "model": "M1", "serial_number": "light188"},
            {"id": "A-COVER", "room_id": "R-P", "name": "Pool Cover", "manufacturer": "Acme", "model": "M1", "serial_number": "pc1"},
            {"id": "A-BELL", "room_id": "R-E", "name": "Doorbell", "manufacturer": "Acme", "model": "M1", "serial_number": "db1"},
            {"id": "A-GHOST", "room_id": "R-E", "name": "Old Lamp", "manufacturer": "X", "model": "Y", "serial_number": "gone"}],
        "services": [
            {"id": "S-LIGHT", "accessory_id": "A-LIGHT", "type": "Lightbulb", "name": "Kitchen Ceiling"},
            {"id": "S-LOCK", "accessory_id": "A-COVER", "type": "Lock Mechanism", "name": "Lock"},
            {"id": "S-SW", "accessory_id": "A-COVER", "type": "Switch", "name": "Switch"},
            {"id": "S-SW2", "accessory_id": "A-COVER", "type": "Switch", "name": "Light"},
            {"id": "S-BELL", "accessory_id": "A-BELL", "type": "Stateless Programmable Switch", "name": "Doorbell"},
            {"id": "S-GHOST", "accessory_id": "A-GHOST", "type": "Lightbulb", "name": "Old Lamp"}],
        "characteristics": [
            {"id": "C-ON", "name": "Kitchen Ceiling", "service_id": "S-LIGHT", "topic": "homekit/Kitchen/Kitchen Ceiling/Power State", "type": "Power State", "format": "bool", "writable": True},
            {"id": "C-BRI", "name": "Kitchen Ceiling", "service_id": "S-LIGHT", "topic": "homekit/Kitchen/Kitchen Ceiling/Brightness", "type": "Brightness", "format": "int", "writable": True},
            {"id": "C-LC", "name": "Pool Cover", "service_id": "S-LOCK", "topic": "homekit/Pool/Pool Cover/Lock Lock Mechanism Current State", "type": "Lock Mechanism Current State", "format": "uint8", "writable": False},
            {"id": "C-LT", "name": "Pool Cover", "service_id": "S-LOCK", "topic": "homekit/Pool/Pool Cover/Lock Lock Mechanism Target State", "type": "Lock Mechanism Target State", "format": "uint8", "writable": True},
            {"id": "C-SW", "name": "Pool Cover", "service_id": "S-SW", "topic": "homekit/Pool/Pool Cover/Switch Power State", "type": "Power State", "format": "bool", "writable": True},
            {"id": "C-SW2", "name": "Pool Cover", "service_id": "S-SW2", "topic": "homekit/Pool/Pool Cover/Light Power State", "type": "Power State", "format": "bool", "writable": True},
            {"id": "C-BELL", "name": "Doorbell", "service_id": "S-BELL", "topic": "homekit/Entrance/Doorbell/Programmable Switch Event", "type": "Programmable Switch Event", "format": "uint8", "writable": False},
            {"id": "C-GHOST", "name": "Old Lamp", "service_id": "S-GHOST", "topic": "homekit/Entrance/Old Lamp/Power State", "type": "Power State", "format": "bool", "writable": True}],
        "scenes": [{"id": "SC-1", "name": "Good Night"}],
    }
