"""A pretend HomeKit bridge for trying the service without a real home (uses HAP-python):
a light, a temperature + humidity sensor that looks like a HomePod's, and a button pressed every 20 s.

    python tests/e2e/fake_accessory.py <state dir> [port]     setup code 031-45-154
"""
import random
import signal
import sys

from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_LIGHTBULB, CATEGORY_SENSOR


class Light(Accessory):
    category = CATEGORY_LIGHTBULB

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.set_info_service(manufacturer="Acme", model="Bulb", serial_number="light188", firmware_revision="1.0")
        s = self.add_preload_service("Lightbulb", chars=["On", "Brightness"])
        self.on = s.configure_char("On", setter_callback=lambda v: print("light on =", v, flush=True))
        self.level = s.configure_char("Brightness", value=40, setter_callback=lambda v: print("light level =", v, flush=True))


class Climate(Accessory):
    category = CATEGORY_SENSOR

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.set_info_service(manufacturer="Apple Inc.", model="HomePod", serial_number="H6", firmware_revision="1.0")
        self.temp = self.add_preload_service("TemperatureSensor").configure_char("CurrentTemperature", value=21.3)
        self.hum = self.add_preload_service("HumiditySensor").configure_char("CurrentRelativeHumidity", value=48)

    @Accessory.run_at_interval(7)
    async def run(self):
        # like a HomePod: the value changes, but no event is sent — only a read sees it
        self.temp.value = round(self.temp.value + random.choice((-0.1, 0.1)), 1)


class Button(Accessory):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.set_info_service(manufacturer="Acme", model="Bell", serial_number="db1", firmware_revision="1.0")
        self.event = self.add_preload_service("StatelessProgrammableSwitch").configure_char("ProgrammableSwitchEvent")

    @Accessory.run_at_interval(20)
    async def run(self):
        self.event.set_value(0)
        print("button pressed", flush=True)


state, port = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 51999
driver = AccessoryDriver(port=port, persist_file=f"{state}/accessory.state", pincode=b"031-45-154")
bridge = Bridge(driver, "Test Bridge")
bridge.add_accessory(Light(driver, "Kitchen Light"))
bridge.add_accessory(Climate(driver, "HomePodSensor 123456"))
bridge.add_accessory(Button(driver, "Doorbell"))
driver.add_accessory(accessory=bridge)
signal.signal(signal.SIGTERM, driver.signal_handler)
driver.start()
