import asyncio
import socket
from ipaddress import IPv6Address

from aiohomekit.characteristic_cache import CharacteristicCacheMemory
from zeroconf.asyncio import AsyncServiceInfo

from homekit_mqtt import linklocal as L

CAM, OWN = "fe80::3e6a:9dff:fe00:1", "fe80::1:2:3:4"


def test_interfaces_with_a_default_route(tmp_path):
    f = tmp_path / "route"
    f.write_text("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                 "eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\n"
                 "docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n"
                 "wlan0\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\n")
    assert L.lan_interfaces(f) == ["eth0", "wlan0"]
    assert L.lan_interfaces(tmp_path / "none") == [] and L.own_addresses(tmp_path / "none") == set()


def test_fallbacks():
    own = {IPv6Address(OWN)}
    assert L.fallbacks(["192.168.1.59", CAM + "%2", CAM], ["eth0", "wlan0"], own) == [CAM + "%eth0", CAM + "%wlan0"]
    assert L.fallbacks(["192.168.1.80", "fd00::1"], ["eth0"], own) == []
    assert L.fallbacks(["192.168.1.72", OWN, CAM], ["eth0"], own) == []      # on this machine


def test_controller_tries_link_local_last(monkeypatch):
    monkeypatch.setattr(L, "lan_interfaces", lambda: ["eth0"])
    monkeypatch.setattr(L, "own_addresses", lambda: set())

    async def go():
        c = L.Controller(char_cache=CharacteristicCacheMemory(), zeroconf_instance=None)
        info = AsyncServiceInfo("_hap._tcp.local.", "Cam._hap._tcp.local.", port=5, server="cam.local.",
                                properties={"id": "AA:BB:CC:DD:EE:FF", "md": "M", "sf": "0"},
                                addresses=[socket.inet_pton(socket.AF_INET6, CAM), socket.inet_aton("192.168.1.59")])
        for _ in range(2):                    # seen again: still once
            c._async_handle_loaded_service_info(info)
            d = c.discoveries["aa:bb:cc:dd:ee:ff"].description
            assert d.address == "192.168.1.59"
            assert d.addresses == ["192.168.1.59", CAM + "%eth0"]
    asyncio.run(go())
