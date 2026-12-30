"""Is a bridge peer on the PC's home network?

A home-only SphereShare invite must be used from the same network as the PC. This test
also works in homes with several private subnets (a router giving phones 10.0.4.x while
the PC sits on 10.0.5.x) because it does not compare netmasks:

* the peer's address is private: RFC 1918 or IPv4 link-local, IPv6 ULA or link-local.
  CGNAT (100.64.0.0/10, which Tailscale also uses) does not count; and
* the connection arrived on one of the PC's own interfaces, not on a tunnel (ZeroTier,
  Tailscale, WireGuard, other VPNs) or a container / VM bridge.

A port-forwarded connection from the internet keeps its public source address, so it
fails the first test even though it lands on the LAN interface.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from typing import Dict, Optional, Union

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "fc00::/7",
        "fe80::/10",
    )
)
_TUNNEL_NAME_PREFIXES = (
    "zt",
    "zerotier",
    "tailscale",
    "utun",
    "tun",
    "tap",
    "wg",
    "wireguard",
    "docker",
    "br-",
    "veth",
    "vethernet",
    "virbr",
    "vmnet",
    "vboxnet",
    "podman",
    "cni",
    "flannel",
    "ppp",
    "ipsec",
    "nordlynx",
    "mullvad",
    "proton",
    "openvpn",
    "loopback",
)
_TUNNEL_NAME_WORDS = ("zerotier", "tailscale", "wireguard", "vpn", "hyper-v", "virtualbox", "vmware")
_LOOPBACK_NAMES = {"lo", "lo0"}

_CACHE_SECONDS = 30.0
_cache_lock = threading.Lock()
_addr_to_iface: Dict[str, str] = {}
_cache_at = 0.0


def normalize(ip: str) -> Optional[IPAddress]:
    """Parse an address string; strips an IPv6 zone and unwraps IPv4-mapped IPv6."""
    try:
        addr = ipaddress.ip_address((ip or "").split("%", 1)[0].strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


def is_loopback(ip: str) -> bool:
    addr = normalize(ip)
    return bool(addr is not None and addr.is_loopback)


def is_private_peer(ip: str) -> bool:
    addr = normalize(ip)
    if addr is None or addr.is_loopback or addr.is_unspecified or addr.is_multicast:
        return False
    return any(addr in net for net in _PRIVATE_NETWORKS if net.version == addr.version)


def is_tunnel_interface(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return True
    if low in _LOOPBACK_NAMES:
        return True
    if low.startswith(_TUNNEL_NAME_PREFIXES):
        return True
    return any(word in low for word in _TUNNEL_NAME_WORDS)


def _refresh_interfaces() -> Dict[str, str]:
    global _addr_to_iface, _cache_at
    now = time.monotonic()
    with _cache_lock:
        if _addr_to_iface and now - _cache_at < _CACHE_SECONDS:
            return dict(_addr_to_iface)
    mapping: Dict[str, str] = {}
    try:
        import psutil

        for name, addrs in psutil.net_if_addrs().items():
            for entry in addrs:
                if entry.family not in (socket.AF_INET, socket.AF_INET6):
                    continue
                addr = normalize(entry.address)
                if addr is not None:
                    mapping[str(addr)] = name
    except Exception:
        mapping = {}
    with _cache_lock:
        _addr_to_iface = mapping
        _cache_at = now
    return dict(mapping)


def interface_for_local_address(local_ip: str) -> Optional[str]:
    addr = normalize(local_ip)
    if addr is None:
        return None
    return _refresh_interfaces().get(str(addr))


def is_home_network_peer(peer_ip: str, local_ip: str) -> bool:
    """True when peer_ip reached this PC from its own LAN (see module docstring)."""
    if not is_private_peer(peer_ip):
        return False
    iface = interface_for_local_address(local_ip)
    if iface is None:
        # Unknown local address: refuse rather than guess.
        return False
    return not is_tunnel_interface(iface)


def _reset_cache_for_tests() -> None:
    global _addr_to_iface, _cache_at
    with _cache_lock:
        _addr_to_iface = {}
        _cache_at = 0.0
