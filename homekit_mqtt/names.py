"""Names for HAP service and characteristic types, as Apple's Home framework words them.

HAP carries a type as a UUID; Apple's own types share one base UUID and differ in the first group
("00000025-0000-1000-8000-0026BB765291" is "25"). The names below are the ones HomeKit apps show
(HMService / HMCharacteristic localizedDescription), because the feed this service publishes keeps
the layout of a HomeKit app's: homekit/<Room>/<Accessory>/<Characteristic name>.

A type that isn't listed gets the accessory's own description of it; a vendor's own type without
one is "Custom", as in HomeKit apps; an Apple type this table doesn't know keeps its short UUID.
"""

from __future__ import annotations

BASE = "-0000-1000-8000-0026BB765291"


def short(uuid: str) -> str:
    """'00000025-0000-1000-8000-0026BB765291' → '25'; a vendor's own UUID stays whole (upper case)."""
    u = str(uuid).upper()
    if len(u) <= 8:                      # already short ("25", "0025")
        return u.lstrip("0") or "0"
    if u.endswith(BASE):
        return u[: -len(BASE)].lstrip("0") or "0"
    return u


ACCESSORY_INFORMATION = "3E"
PROTOCOL_INFORMATION = "A2"
HIDDEN_SERVICES = {ACCESSORY_INFORMATION, PROTOCOL_INFORMATION}

NAME = "23"
MANUFACTURER = "20"
MODEL = "21"
SERIAL_NUMBER = "30"
PROGRAMMABLE_SWITCH_EVENT = "73"

SERVICES = {
    "3E": "Accessory Information",
    "A2": "Protocol Information",
    "43": "Lightbulb",
    "49": "Switch",
    "47": "Outlet",
    "4A": "Thermostat",
    "40": "Fan",
    "B7": "Fan",
    "41": "Garage Door Opener",
    "45": "Lock Mechanism",
    "44": "Lock Management",
    "8A": "Temperature Sensor",
    "82": "Humidity Sensor",
    "85": "Motion Sensor",
    "86": "Occupancy Sensor",
    "80": "Contact Sensor",
    "83": "Leak Sensor",
    "84": "Light Sensor",
    "87": "Smoke Sensor",
    "7F": "Carbon Monoxide Sensor",
    "97": "Carbon Dioxide Sensor",
    "8D": "Air Quality Sensor",
    "7E": "Security System",
    "89": "Stateless Programmable Switch",
    "88": "Stateful Programmable Switch",
    "8C": "Window Covering",
    "8B": "Window",
    "81": "Door",
    "96": "Battery",
    "121": "Doorbell",
    "BB": "Air Purifier",
    "BC": "Heater-Cooler",
    "BD": "Humidifier-Dehumidifier",
    "B9": "Slats",
    "BA": "Filter Maintenance",
    "CF": "Irrigation System",
    "D0": "Valve",
    "D7": "Faucet",
    "CC": "Label",
    "D8": "Television",
    "D9": "Input Source",
    "113": "Speaker",
    "112": "Microphone",
    "228": "Smart Speaker",
    "110": "Camera RTP Stream Management",
    "21A": "Camera Operating Mode",
    "204": "Camera Recording Management",
    "129": "Data Stream Transport Management",
    "125": "Target Control",
    "122": "Target Control Management",
    "260": "Access Code",
    "266": "NFC Access",
    "22A": "Wi-Fi Transport",
    "701": "Thread Transport",
    "239": "Accessory Runtime Information",
    "237": "Diagnostics",
}

CHARACTERISTICS = {
    "14": "Identify",
    "20": "Manufacturer",
    "21": "Model",
    "23": "Name",
    "30": "Serial Number",
    "52": "Firmware Version",
    "53": "Hardware Version",
    "54": "Software Version",
    "37": "Version",
    "A6": "Accessory Flags",
    "25": "Power State",
    "8": "Brightness",
    "13": "Hue",
    "2F": "Saturation",
    "CE": "Color Temperature",
    "11": "Current Temperature",
    "35": "Target Temperature",
    "36": "Temperature Display Units",
    "F": "Current Heating Cooling State",
    "33": "Target Heating Cooling State",
    "10": "Current Relative Humidity",
    "34": "Target Relative Humidity",
    "D": "Cooling Threshold Temperature",
    "12": "Heating Threshold Temperature",
    "1D": "Lock Mechanism Current State",
    "1E": "Lock Mechanism Target State",
    "19": "Lock Control Point",
    "1A": "Auto Security Timeout",
    "1C": "Lock Last Known Action",
    "1F": "Logs",
    "1": "Administrator Only Access",
    "5": "Audio Feedback",
    "E": "Current Door State",
    "32": "Target Door State",
    "24": "Obstruction Detected",
    "22": "Motion Detected",
    "71": "Occupancy Detected",
    "6A": "Contact Sensor State",
    "70": "Leak Detected",
    "76": "Smoke Detected",
    "69": "Carbon Monoxide Detected",
    "90": "Carbon Monoxide Level",
    "91": "Carbon Monoxide Peak Level",
    "92": "Carbon Dioxide Detected",
    "93": "Carbon Dioxide Level",
    "94": "Carbon Dioxide Peak Level",
    "6B": "Current Light Level",
    "6D": "Current Position",
    "7C": "Target Position",
    "72": "Position State",
    "6F": "Hold Position",
    "6C": "Current Horizontal Tilt Angle",
    "6E": "Current Vertical Tilt Angle",
    "7B": "Target Horizontal Tilt Angle",
    "7D": "Target Vertical Tilt Angle",
    "C1": "Current Tilt Angle",
    "C2": "Target Tilt Angle",
    "C0": "Slat Type",
    "AA": "Current Slat State",
    "73": "Programmable Switch Event",
    "74": "Programmable Switch Output State",
    "CB": "Label Index",
    "CD": "Label Namespace",
    "68": "Battery Level",
    "8F": "Charging State",
    "79": "Status Low Battery",
    "75": "Status Active",
    "77": "Status Fault",
    "78": "Status Jammed",
    "7A": "Status Tampered",
    "B0": "Active",
    "29": "Rotation Speed",
    "28": "Rotation Direction",
    "B6": "Swing Mode",
    "AF": "Current Fan State",
    "BF": "Target Fan State",
    "A7": "Lock Physical Controls",
    "B1": "Current Heater Cooler State",
    "B2": "Target Heater Cooler State",
    "B3": "Current Humidifier-Dehumidifier State",
    "B4": "Target Humidifier-Dehumidifier State",
    "B5": "Water Level",
    "C9": "Dehumidifier Threshold",
    "CA": "Humidifier Threshold",
    "A9": "Current Air Purifier State",
    "A8": "Target Air Purifier State",
    "95": "Air Quality",
    "C6": "PM2.5 Density",
    "C7": "PM10 Density",
    "C8": "Volatile Organic Compound Density",
    "C3": "Ozone Density",
    "C4": "Nitrogen Dioxide Density",
    "C5": "Sulphur Dioxide Density",
    "64": "Air Particulate Density",
    "65": "Air Particulate Size",
    "AB": "Filter Life Level",
    "AC": "Filter Change Indication",
    "AD": "Reset Filter Indication",
    "26": "Outlet In Use",
    "D2": "In Use",
    "D5": "Valve Type",
    "D4": "Remaining Duration",
    "D3": "Set Duration",
    "D1": "Program Mode",
    "D6": "Is Configured",
    "66": "Current Security System State",
    "67": "Target Security System State",
    "8E": "Security System Alarm Type",
    "11A": "Mute",
    "119": "Volume",
    "E7": "Active Identifier",
    "E3": "Configured Name",
    "E8": "Sleep Discovery Mode",
    "DD": "Closed Captions",
    "E1": "Remote Key",
    "DF": "Power Mode Selection",
    "E2": "Picture Mode",
    "DB": "Input Source Type",
    "DC": "Input Device Type",
    "E6": "Identifier",
    "135": "Current Visibility State",
    "134": "Target Visibility State",
    "136": "Display Order",
    "E0": "Current Media State",
    "137": "Target Media State",
    "11B": "Night Vision",
    "223": "Event Snapshots Active",
    "21B": "HomeKit Camera Active",
    "225": "Periodic Snapshots Active",
    "21D": "Camera Operating Mode Indicator",
    "227": "Manually Disabled",
    "226": "Recording Audio Active",
    "21C": "Third Party Camera Active",
    "B": "Bridging State",
}


CUSTOM = "Custom"       # what HomeKit apps call a vendor's own service or characteristic


def service_name(type_uuid: str) -> str:
    s = short(type_uuid)
    return SERVICES.get(s) or (CUSTOM if len(s) > 8 else s)


def characteristic_name(type_uuid: str, description: str | None = None) -> str:
    s = short(type_uuid)
    return CHARACTERISTICS.get(s) or (description or "").strip() or (CUSTOM if len(s) > 8 else s)
