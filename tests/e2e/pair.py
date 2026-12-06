"""Pair with the pretend bridge (fake_accessory.py) and write an identity file for it.

    python tests/e2e/pair.py <identity.json> [setup code]
"""
import asyncio
import json
import os
import sys

from aiohomekit.characteristic_cache import CharacteristicCacheMemory
from aiohomekit.controller.ip import IpController
from aiohomekit.zeroconf import HAP_TYPE_TCP, ZeroconfServiceListener
from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf


async def main(out, pin):
    azc = AsyncZeroconf()
    browser = AsyncServiceBrowser(azc.zeroconf, [HAP_TYPE_TCP], listener=ZeroconfServiceListener())
    controller = IpController(char_cache=CharacteristicCacheMemory(), zeroconf_instance=azc)
    await controller.async_start()
    await asyncio.sleep(5)
    found = [d for d in controller.discoveries.values() if d.description.name.startswith("Test Bridge")]
    if not found:
        sys.exit("the pretend bridge isn't on the network")
    finish = await found[0].async_start_pairing("test")
    pairing = await finish(pin)
    data = pairing.pairing_data
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"controllers": [{k: data[k] for k in ("iOSPairingId", "iOSDeviceLTSK", "iOSDeviceLTPK")}],
                   "accessories": {data["AccessoryPairingID"]: data["AccessoryLTPK"]}}, f, indent=2)
    print("paired with", data["AccessoryPairingID"])
    await pairing.shutdown()
    await controller.async_stop()
    await browser.async_cancel()
    await azc.async_close()

asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "031-45-154"))
