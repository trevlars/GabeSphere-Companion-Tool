"""Minimal X.509 / RSA helpers in pure Python (the Companion ships no crypto library).

Only what the bridge needs to check that a command was signed by a device Sunshine
has paired: read the RSA public key out of a client certificate, fingerprint the
certificate, and verify an RSASSA-PKCS1-v1_5 / SHA-256 signature.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
from typing import List, Optional, Tuple

_PEM_RE = re.compile(rb"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", re.S)
_RSA_ENCRYPTION_OID = bytes.fromhex("2a864886f70d010101")  # 1.2.840.113549.1.1.1
# DER DigestInfo prefix for SHA-256 (RFC 8017 section 9.2, note 1).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
# Moonlight clients make 2048-bit keys. Anything weaker is not a paired GabeSphere device.
MIN_MODULUS_BITS = 2048


def pem_to_der(pem) -> Optional[bytes]:
    """DER bytes of the first certificate in a PEM string, or None."""
    if isinstance(pem, str):
        pem = pem.encode("ascii", "ignore")
    if not pem:
        return None
    match = _PEM_RE.search(pem)
    if not match:
        return None
    body = b"".join(match.group(1).split())
    try:
        return base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None


def fingerprint(der: bytes) -> str:
    """Lowercase hex SHA-256 of the certificate DER (what the app sends as SIG1 <fp>)."""
    return hashlib.sha256(der).hexdigest()


def _tlv(buf: bytes, pos: int) -> Tuple[int, int, int]:
    """(tag, value start, value end) of the DER element at pos."""
    if pos + 2 > len(buf):
        raise ValueError("truncated header")
    tag = buf[pos]
    length = buf[pos + 1]
    pos += 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or pos + count > len(buf):
            raise ValueError("bad length")
        length = int.from_bytes(buf[pos : pos + count], "big")
        pos += count
    end = pos + length
    if end > len(buf):
        raise ValueError("truncated value")
    return tag, pos, end


def _children(buf: bytes, start: int, end: int) -> List[Tuple[int, int, int]]:
    out = []
    pos = start
    while pos < end:
        tag, vstart, vend = _tlv(buf, pos)
        out.append((tag, vstart, vend))
        pos = vend
    return out


def rsa_public_key(der: bytes) -> Optional[Tuple[int, int]]:
    """(modulus, exponent) from an X.509 certificate with an RSA key, else None."""
    try:
        tag, start, end = _tlv(der, 0)
        if tag != 0x30:
            return None
        tbs_tag, tbs_start, tbs_end = _children(der, start, end)[0]
        if tbs_tag != 0x30:
            return None
        tbs = _children(der, tbs_start, tbs_end)
        index = 1 if tbs and tbs[0][0] == 0xA0 else 0  # optional [0] version
        # serialNumber, signature, issuer, validity, subject, subjectPublicKeyInfo
        spki_tag, spki_start, spki_end = tbs[index + 5]
        if spki_tag != 0x30:
            return None
        spki = _children(der, spki_start, spki_end)
        alg_tag, alg_start, alg_end = spki[0]
        if alg_tag != 0x30:
            return None
        oid_tag, oid_start, oid_end = _children(der, alg_start, alg_end)[0]
        if oid_tag != 0x06 or der[oid_start:oid_end] != _RSA_ENCRYPTION_OID:
            return None
        bits_tag, bits_start, bits_end = spki[1]
        if bits_tag != 0x03 or bits_start >= bits_end or der[bits_start] != 0:
            return None
        key_tag, key_start, key_end = _tlv(der, bits_start + 1)
        if key_tag != 0x30:
            return None
        parts = _children(der, key_start, key_end)
        if len(parts) < 2 or parts[0][0] != 0x02 or parts[1][0] != 0x02:
            return None
        modulus = int.from_bytes(der[parts[0][1] : parts[0][2]], "big")
        exponent = int.from_bytes(der[parts[1][1] : parts[1][2]], "big")
    except (ValueError, IndexError):
        return None
    if modulus.bit_length() < MIN_MODULUS_BITS or exponent < 3 or exponent % 2 == 0:
        return None
    return modulus, exponent


def verify_pkcs1_sha256(modulus: int, exponent: int, message: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 verification with SHA-256 (RFC 8017 section 8.2.2)."""
    size = (modulus.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    value = int.from_bytes(signature, "big")
    if value >= modulus:
        return False
    encoded = pow(value, exponent, modulus).to_bytes(size, "big")
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if size < len(digest_info) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    return hmac.compare_digest(encoded, expected)
