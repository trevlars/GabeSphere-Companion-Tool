"""Who is talking to the bridge: the PC owner, a guest, or anybody.

Commands that hand out access to this PC (INVITE, JOINACK, TRUSTED, …) must come from
one of the owner's devices. An owner device is a client Sunshine has paired that the
Companion did not pair as a guest. Such a device proves it is talking by signing the
command with the private key of its Moonlight client certificate, the certificate
Sunshine stored when it paired:

    <VERB> SIG1:<fp>:<seconds>:<nonce>:<signature>:<payload>

* fp         lowercase hex SHA-256 of the certificate DER
* seconds    Unix time; accepted within MAX_SKEW_SECONDS of the PC's clock
* nonce      32–64 lowercase hex characters, never reused within NONCE_TTL_SECONDS
* signature  base64 RSASSA-PKCS1-v1_5 / SHA-256 over
             b"GSBRIDGE1\\n<VERB>\\n<seconds>\\n<nonce>\\n<payload>" (payload as UTF-8)
* payload    the verb's usual argument (JSON or text), unchanged

Requests from loopback (the PC itself: the Companion GUI, CLI, doctor) count as the
owner. Everything else is anonymous unless signed. Signing is accepted on every verb, so
apps can sign all their commands; the bridge decides which verbs require it.

The bridge is plain TCP: a signature proves who sent a command, it does not hide it.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from host_tuning import guest_access
from host_tuning import home_network
from host_tuning import x509_rsa

SIG_PREFIX = "SIG1:"
SIGNING_CONTEXT = b"GSBRIDGE1"
MAX_SKEW_SECONDS = 300
NONCE_TTL_SECONDS = 600
_FP_RE = re.compile(r"^[0-9a-f]{64}$")
_NONCE_RE = re.compile(r"^[0-9a-f]{32,64}$")


@dataclass(frozen=True)
class PairedDevice:
    uuid: str
    name: str
    fingerprint: str
    modulus: int
    exponent: int


@dataclass
class AuthContext:
    peer: str = ""
    local: str = ""
    loopback: bool = False
    home: bool = False  # peer reached the PC from its own LAN (or is the PC itself)
    signed: bool = False  # a Sunshine-paired device signed this command
    device_uuid: str = ""
    device_name: str = ""
    fingerprint: str = ""
    device_is_guest: bool = False
    error: str = ""

    @property
    def owner(self) -> bool:
        return self.loopback or (self.signed and not self.device_is_guest)

    def describe(self) -> str:
        if self.loopback:
            return "loopback"
        if self.signed:
            return ("guest:" if self.device_is_guest else "owner:") + (self.device_uuid or "?")[:8]
        return "anonymous"


_devices_lock = threading.Lock()
_devices_cache: Tuple[str, float, List[PairedDevice]] = ("", 0.0, [])
_nonce_lock = threading.Lock()
_nonces: Dict[str, float] = {}


def _state_path() -> str:
    from host_tuning import sunshine_admin

    return sunshine_admin._state_path()


def paired_devices() -> List[PairedDevice]:
    """Clients in Sunshine's state file that have a usable RSA certificate."""
    global _devices_cache
    path = _state_path()
    if not path:
        return []
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    with _devices_lock:
        cached_path, cached_mtime, cached = _devices_cache
        if cached_path == path and cached_mtime == mtime:
            return list(cached)
    devices: List[PairedDevice] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        rows = (state.get("root") or {}).get("named_devices") or []
    except (OSError, ValueError, AttributeError) as exc:
        logging.warning("owner_auth: cannot read Sunshine paired devices (%s): %s", path, exc)
        rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        der = x509_rsa.pem_to_der(row.get("cert") or "")
        if not der:
            continue
        key = x509_rsa.rsa_public_key(der)
        if not key:
            continue
        devices.append(
            PairedDevice(
                uuid=str(row.get("uuid") or ""),
                name=str(row.get("name") or ""),
                fingerprint=x509_rsa.fingerprint(der),
                modulus=key[0],
                exponent=key[1],
            )
        )
    with _devices_lock:
        _devices_cache = (path, mtime, devices)
    return list(devices)


def find_device(fingerprint: str) -> Optional[PairedDevice]:
    fingerprint = (fingerprint or "").lower()
    for device in paired_devices():
        if device.fingerprint == fingerprint:
            return device
    return None


def is_guest_device(device: PairedDevice) -> bool:
    return guest_access.is_guest_name(device.name) or guest_access.is_registered_guest(device.uuid)


def owner_device_count() -> int:
    return sum(1 for d in paired_devices() if not is_guest_device(d))


def signing_message(verb: str, seconds: str, nonce: str, payload: str) -> bytes:
    return b"\n".join(
        [SIGNING_CONTEXT, verb.encode("utf-8"), seconds.encode("ascii"), nonce.encode("ascii"), payload.encode("utf-8")]
    )


def _split(arg: str) -> Optional[Tuple[str, str, str, str, str]]:
    if not arg.startswith(SIG_PREFIX):
        return None
    parts = arg[len(SIG_PREFIX) :].split(":", 4)
    if len(parts) != 5:
        raise ValueError("bad_signature_format")
    return parts[0], parts[1], parts[2], parts[3], parts[4]


def _remember_nonce(key: str, now: float) -> bool:
    with _nonce_lock:
        for stale in [k for k, expires in _nonces.items() if expires <= now]:
            del _nonces[stale]
        if key in _nonces:
            return False
        _nonces[key] = now + NONCE_TTL_SECONDS
        return True


def authenticate(verb: str, arg: str, peer: str, local: str, now: Optional[float] = None) -> Tuple[AuthContext, str]:
    """Classify the sender and return (context, payload without the SIG1 envelope)."""
    now = time.time() if now is None else now
    loopback = home_network.is_loopback(peer)
    ctx = AuthContext(
        peer=peer,
        local=local,
        loopback=loopback,
        home=loopback or home_network.is_home_network_peer(peer, local),
    )
    try:
        parts = _split(arg or "")
    except ValueError as exc:
        ctx.error = str(exc)
        return ctx, ""
    if parts is None:
        return ctx, arg
    fp, seconds, nonce, sig_b64, payload = parts
    fp = fp.strip().lower()
    nonce = nonce.strip().lower()
    if not _FP_RE.match(fp) or not _NONCE_RE.match(nonce) or not seconds.isdigit():
        ctx.error = "bad_signature_format"
        return ctx, ""
    if abs(now - int(seconds)) > MAX_SKEW_SECONDS:
        ctx.error = "stale_signature"
        return ctx, ""
    try:
        signature = base64.b64decode(sig_b64, validate=True)
    except (binascii.Error, ValueError):
        ctx.error = "bad_signature_format"
        return ctx, ""
    device = find_device(fp)
    if device is None:
        ctx.error = "unknown_device"
        return ctx, ""
    message = signing_message(verb, seconds, nonce, payload)
    if not x509_rsa.verify_pkcs1_sha256(device.modulus, device.exponent, message, signature):
        ctx.error = "bad_signature"
        return ctx, ""
    if not _remember_nonce(fp + ":" + nonce, now):
        ctx.error = "replayed_signature"
        return ctx, ""
    ctx.signed = True
    ctx.device_uuid = device.uuid
    ctx.device_name = device.name
    ctx.fingerprint = fp
    ctx.device_is_guest = is_guest_device(device)
    return ctx, payload


def _reset_for_tests() -> None:
    global _devices_cache
    with _devices_lock:
        _devices_cache = ("", 0.0, [])
    with _nonce_lock:
        _nonces.clear()
