"""Reach an accessory on its IPv6 link-local address when its ordinary address doesn't answer.

An accessory whose DHCP failed (seen with an Eve Outdoor Cam after a Wi-Fi drop) keeps announcing an IPv4 address
it no longer has, while its fe80:: address, which needs no DHCP, works. aiohomekit leaves link-local addresses out
of what it connects to; `Controller` puts them back, last in the list. aiohomekit tries the list in order, moving
on to the next after a moment without an answer, so an accessory that answers as usual is still reached as usual.
Whatever answers must still prove it is the accessory we hold the key for.
"""

from __future__ import annotations

from ipaddress import IPv6Address, ip_address
from pathlib import Path

from aiohomekit.controller.ip import IpController
from zeroconf import IPVersion

ROUTES, ADDRESSES = Path("/proc/net/route"), Path("/proc/net/if_inet6")


def lan_interfaces(routes: Path = ROUTES) -> list[str]:
    """The interfaces that lead to the home's network: those with a default route (not Docker's and such)."""
    try:
        rows = [line.split() for line in routes.read_text().splitlines()[1:]]
    except OSError:
        return []
    return list(dict.fromkeys(r[0] for r in rows if len(r) > 7 and r[1] == r[7] == "00000000"))


def own_addresses(addresses: Path = ADDRESSES) -> set[IPv6Address]:
    try:
        return {IPv6Address(bytes.fromhex(line.split()[0])) for line in addresses.read_text().splitlines()}
    except (OSError, ValueError, IndexError):
        return set()


def fallbacks(announced: list[str], interfaces: list[str], own: set[IPv6Address]) -> list[str]:
    """The link-local addresses to try, each with the interface to use (it means nothing without one). None for
    something on this machine: that never depends on the network."""
    found = []
    for text in announced:
        ip = ip_address(text.partition("%")[0])
        if ip in own:
            return []
        if ip.version == 6 and ip.is_link_local:
            found.append(ip)
    return [f"{ip}%{name}" for ip in dict.fromkeys(found) for name in interfaces]


class Controller(IpController):
    def _async_handle_loaded_service_info(self, info) -> None:
        super()._async_handle_loaded_service_info(info)
        accessory_id = (info.decoded_properties.get("id") or "").lower()
        discovery = self.discoveries.get(accessory_id)
        if discovery is None:
            return
        # the same list its pairing reads at every connection attempt
        addresses = discovery.description.addresses
        addresses += [a for a in fallbacks(info.parsed_addresses(IPVersion.All), lan_interfaces(), own_addresses())
                      if a not in addresses]
