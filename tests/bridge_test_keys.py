"""Test-only RSA keys and client certificates, made in pure Python at run time.

No private key is committed. Keys come from a seeded generator so runs are repeatable,
and each (bits, seed) pair is generated once per process.
"""

from __future__ import annotations

import base64
import hashlib
import random
from functools import lru_cache
from typing import Tuple

_SMALL_PRIMES = [p for p in range(3, 3000) if all(p % q for q in range(2, int(p ** 0.5) + 1))]
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _probable_prime(n: int, rng: random.Random, rounds: int = 20) -> bool:
    if n < 2:
        return False
    for p in _SMALL_PRIMES:
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        a = rng.randrange(2, n - 2)
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int, rng: random.Random) -> int:
    while True:
        candidate = rng.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _probable_prime(candidate, rng):
            return candidate


@lru_cache(maxsize=None)
def rsa_key(bits: int = 2048, seed: int = 1) -> Tuple[int, int, int]:
    """(n, e, d)."""
    rng = random.Random(seed)
    e = 65537
    while True:
        p = _prime(bits // 2, rng)
        q = _prime(bits // 2, rng)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        if phi % e == 0:
            continue
        n = p * q
        if n.bit_length() != bits:
            continue
        return n, e, pow(e, -1, phi)


def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _len(len(content)) + content


def _int(value: int) -> bytes:
    raw = value.to_bytes(max(1, (value.bit_length() + 8) // 8), "big")
    return _tlv(0x02, raw)


def _seq(*items: bytes) -> bytes:
    return _tlv(0x30, b"".join(items))


_RSA_ALG = _seq(_tlv(0x06, bytes.fromhex("2a864886f70d010101")), b"\x05\x00")
_SHA256_RSA_ALG = _seq(_tlv(0x06, bytes.fromhex("2a864886f70d01010b")), b"\x05\x00")
_NAME = _seq(_tlv(0x31, _seq(_tlv(0x06, bytes.fromhex("550403")), _tlv(0x0C, b"NVIDIA GameStream Client"))))
_VALIDITY = _seq(_tlv(0x17, b"260101000000Z"), _tlv(0x17, b"460101000000Z"))


def certificate_der(n: int, e: int) -> bytes:
    """A structurally valid X.509 v3 certificate carrying (n, e). Its own signature is not
    checked by anything (Sunshine and the bridge only use the public key)."""
    spki = _seq(_RSA_ALG, _tlv(0x03, b"\x00" + _seq(_int(n), _int(e))))
    tbs = _seq(_tlv(0xA0, _int(2)), _int(12345), _SHA256_RSA_ALG, _NAME, _VALIDITY, _NAME, spki)
    return _seq(tbs, _SHA256_RSA_ALG, _tlv(0x03, b"\x00" + b"\x01" * 256))


def certificate_pem(n: int, e: int) -> str:
    body = base64.b64encode(certificate_der(n, e)).decode("ascii")
    lines = [body[i : i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n"


def sign(n: int, d: int, message: bytes) -> bytes:
    size = (n.bit_length() + 7) // 8
    t = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    em = b"\x00\x01" + b"\xff" * (size - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(size, "big")


def signed_arg(verb: str, payload: str, key: Tuple[int, int, int], *, seconds: int, nonce: str = "") -> str:
    """The SIG1 envelope a GabeSphere app sends (see host_tuning/owner_auth.py)."""
    from host_tuning import owner_auth, x509_rsa

    n, e, d = key
    fp = x509_rsa.fingerprint(certificate_der(n, e))
    nonce = nonce or hashlib.sha256(f"{verb}{payload}{seconds}{random.random()}".encode()).hexdigest()[:32]
    message = owner_auth.signing_message(verb, str(seconds), nonce, payload)
    sig = base64.b64encode(sign(n, d, message)).decode("ascii")
    return f"SIG1:{fp}:{seconds}:{nonce}:{sig}:{payload}"
