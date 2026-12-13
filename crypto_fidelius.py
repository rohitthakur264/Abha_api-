"""
ABDM Fidelius Encryption & Decryption Engine (M2 / M3 Data Transfer)
Implements official NHA ABDM Fidelius specification:
  - Curve25519 Short Weierstrass form (matching BouncyCastle `curve25519` / ABDM PHR & fidelius-cli)
    plus compatibility fallback for 32-byte raw X25519 / SPKI DER keys
  - 32-byte Cryptographic Nonces
  - Nonce XOR -> first 20 bytes as HKDF-SHA256 salt, last 12 bytes as AES-GCM IV
  - HKDF-SHA256 with empty `info` (32-byte AES-256 key from shared secret X-coordinate)
  - AES-GCM 256-bit encryption / decryption (ciphertext || 16-byte tag, no prepended IV)
  - MD5 checksum of plaintext payload per ABDM M2/M3 transfer contract
"""

import base64
import hashlib
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import load_der_public_key

log = logging.getLogger("abdm-fidelius")

# BouncyCastle Short-Weierstrass Curve25519 domain parameters
_P = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFED
_A = 0x2AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA984914A144
_B = 0x7B425ED097B425ED097B425ED097B425ED097B425ED097B4260B5E9C7710C864
_GX = 0x2AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAD245A
_GY = 0x20AE19A1B8A086B4E01EDD2C7748D14C923D4D7E6D7C61B229E9C5A27ECED3D9
_N = 0x1000000000000000000000000000000014DEF9DEA2F79CD65812631A5CF5D3ED


def _now_iso(offset_hours: int = 48) -> str:
    """Return ISO-8601 timestamp with UTC offset."""
    dt = datetime.now(timezone.utc) + timedelta(hours=offset_hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _is_on_curve(x: int, y: int) -> bool:
    return (y * y - (x * x * x + _A * x + _B)) % _P == 0


def _ec_add_proj(p1: tuple[int, int, int] | None, p2: tuple[int, int, int] | None) -> tuple[int, int, int] | None:
    """Jacobian projective point addition on short Weierstrass curve."""
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1, z1 = p1
    x2, y2, z2 = p2
    z1_sq = (z1 * z1) % _P
    z2_sq = (z2 * z2) % _P
    u1 = (x1 * z2_sq) % _P
    u2 = (x2 * z1_sq) % _P
    s1 = (y1 * z2 * z2_sq) % _P
    s2 = (y2 * z1 * z1_sq) % _P
    if u1 == u2:
        if s1 != s2:
            return None
        return _ec_double_proj(p1)
    h = (u2 - u1) % _P
    r = (s2 - s1) % _P
    h_sq = (h * h) % _P
    h_cu = (h * h_sq) % _P
    v = (u1 * h_sq) % _P
    x3 = (r * r - h_cu - 2 * v) % _P
    y3 = (r * (v - x3) - s1 * h_cu) % _P
    z3 = (h * z1 * z2) % _P
    return (x3, y3, z3)


def _ec_double_proj(pt: tuple[int, int, int] | None) -> tuple[int, int, int] | None:
    """Jacobian projective point doubling on short Weierstrass curve."""
    if pt is None:
        return None
    x1, y1, z1 = pt
    if y1 == 0 or z1 == 0:
        return None
    y1_sq = (y1 * y1) % _P
    s = (4 * x1 * y1_sq) % _P
    z1_4 = pow(z1, 4, _P)
    m = (3 * x1 * x1 + _A * z1_4) % _P
    x3 = (m * m - 2 * s) % _P
    y3 = (m * (s - x3) - 8 * y1_sq * y1_sq) % _P
    z3 = (2 * y1 * z1) % _P
    return (x3, y3, z3)


def _scalar_mult_x(k: int, qx: int, qy: int) -> int:
    """Compute scalar multiplication k * Q and return affine X-coordinate."""
    if not _is_on_curve(qx, qy):
        raise ValueError("Peer public key point is not on BouncyCastle Curve25519")
    res = None
    add: tuple[int, int, int] | None = (qx % _P, qy % _P, 1)
    while k > 0:
        if k & 1:
            res = _ec_add_proj(res, add)
        add = _ec_double_proj(add)
        k >>= 1
    if res is None or res[2] == 0:
        raise ValueError("Invalid ECDH shared point at infinity")
    rx, _, rz = res
    z_inv = pow(rz, -1, _P)
    return (rx * z_inv * z_inv) % _P


def _extract_uncompressed_point(pub_raw: bytes) -> tuple[int, int] | None:
    """Extract (x, y) from raw 65-byte uncompressed EC point or X.509 SPKI DER."""
    if len(pub_raw) == 65 and pub_raw[0] == 0x04:
        return int.from_bytes(pub_raw[1:33], "big"), int.from_bytes(pub_raw[33:65], "big")
    # X.509 SubjectPublicKeyInfo BIT STRING wrapping 65-byte uncompressed EC point: ... 03 42 00 04 <64B>
    marker = b"\x03\x42\x00\x04"
    idx = pub_raw.find(marker)
    if idx != -1 and len(pub_raw) >= idx + 4 + 64:
        pt = pub_raw[idx + 3 : idx + 3 + 65]
        return int.from_bytes(pt[1:33], "big"), int.from_bytes(pt[33:65], "big")
    if len(pub_raw) > 65 and pub_raw[-65] == 0x04:
        pt = pub_raw[-65:]
        return int.from_bytes(pt[1:33], "big"), int.from_bytes(pt[33:65], "big")
    return None


def _compute_shared_secret(priv_b64: str, peer_pub_b64: str) -> bytes:
    """
    Compute 32-byte ECDH shared secret X-coordinate.
    Supports:
      - BouncyCastle Short-Weierstrass Curve25519 (65-byte 0x04||X||Y or X.509 DER) [ABDM official]
      - RFC 7748 Montgomery X25519 (32-byte raw or 44-byte SPKI DER) [fallback]
    """
    priv_raw = base64.b64decode(priv_b64)
    peer_raw = base64.b64decode(peer_pub_b64)

    ec_point = _extract_uncompressed_point(peer_raw)
    if ec_point is not None:
        d = int.from_bytes(priv_raw[-32:], "big") % _N
        if d == 0:
            raise ValueError("Invalid Curve25519 private scalar")
        sx = _scalar_mult_x(d, ec_point[0], ec_point[1])
        return sx.to_bytes(32, "big")

    # Fallback: 32-byte raw X25519 or 44-byte X25519 SPKI DER
    priv_x = x25519.X25519PrivateKey.from_private_bytes(priv_raw[-32:])
    if len(peer_raw) == 32:
        peer_x = x25519.X25519PublicKey.from_public_bytes(peer_raw)
    else:
        peer_x = load_der_public_key(peer_raw)
    return priv_x.exchange(peer_x)


def generate_keypair() -> Tuple[str, str, str]:
    """
    Generate an ABDM-compatible Curve25519 (Short-Weierstrass) keypair and 32-byte nonce.
    Returns:
        (private_key_b64, public_key_b64, nonce_b64)
        where public_key_b64 is the 65-byte uncompressed point (0x04 || X || Y) used by ABDM PHR/Fidelius.
    """
    d = secrets.randbelow(_N - 1) + 1
    # Compute affine Q = d * G
    res = None
    add: tuple[int, int, int] | None = (_GX, _GY, 1)
    k = d
    while k > 0:
        if k & 1:
            res = _ec_add_proj(res, add)
        add = _ec_double_proj(add)
        k >>= 1
    if res is None or res[2] == 0:
        raise RuntimeError("Failed to generate Curve25519 public point")
    rx, ry, rz = res
    z_inv = pow(rz, -1, _P)
    z_inv2 = (z_inv * z_inv) % _P
    z_inv3 = (z_inv2 * z_inv) % _P
    qx = (rx * z_inv2) % _P
    qy = (ry * z_inv3) % _P

    priv_bytes = d.to_bytes(32, "big")
    pub_bytes = b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")
    nonce_bytes = os.urandom(32)

    return (
        base64.b64encode(priv_bytes).decode("utf-8"),
        base64.b64encode(pub_bytes).decode("utf-8"),
        base64.b64encode(nonce_bytes).decode("utf-8"),
    )


def create_key_material(public_key_b64: str, nonce_b64: str, expiry_hours: int = 48) -> Dict[str, Any]:
    """
    Build the standard ABDM keyMaterial dictionary for hiRequest or dataPush.
    """
    return {
        "cryptoAlg": "ECDH",
        "curve": "Curve25519",
        "dhPublicKey": {
            "expiry": _now_iso(expiry_hours),
            "parameters": "Curve25519/32byte random key",
            "keyValue": public_key_b64,
        },
        "nonce": nonce_b64,
    }


def _derive_fidelius_key_and_iv(
    shared_secret: bytes,
    sender_nonce: bytes,
    receiver_nonce: bytes,
) -> Tuple[bytes, bytes]:
    """
    Official ABDM Fidelius KDF:
      XOR the two 32-byte nonces:
        - first 20 bytes = HKDF-SHA256 salt
        - last 12 bytes  = AES-256-GCM IV
      HKDF info is empty (`b""`).
    """
    xor_nonce = bytes(a ^ b for a, b in zip(sender_nonce, receiver_nonce))
    salt = xor_nonce[:20]
    iv = xor_nonce[20:32]
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"",
    )
    return hkdf.derive(shared_secret), iv


def _derive_legacy_aes_key(shared_secret: bytes, sender_nonce: bytes, receiver_nonce: bytes) -> bytes:
    """Legacy fallback KDF (full 32-byte XOR salt, non-empty info) for decrypting older local payloads."""
    salt = bytes(a ^ b for a, b in zip(sender_nonce, receiver_nonce))
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"Fidelius Key Derivation",
    )
    return hkdf.derive(shared_secret)


def encrypt_health_data(
    plain_text_or_json: Any,
    sender_priv_b64: str,
    sender_nonce_b64: str,
    receiver_pub_b64: str,
    receiver_nonce_b64: str,
) -> Tuple[str, str]:
    """
    Encrypt FHIR bundle / medical data using official ABDM Fidelius:
      Curve25519 ECDH -> HKDF-SHA256 (20B salt, empty info) -> AES-256-GCM (12B XOR IV, 16B tag appended).
    Returns:
        (encrypted_b64, checksum_md5)
    """
    if isinstance(plain_text_or_json, (dict, list)):
        payload_bytes = json.dumps(plain_text_or_json).encode("utf-8")
    elif isinstance(plain_text_or_json, str):
        payload_bytes = plain_text_or_json.encode("utf-8")
    else:
        payload_bytes = bytes(plain_text_or_json)

    checksum = hashlib.md5(payload_bytes).hexdigest()

    shared_secret = _compute_shared_secret(sender_priv_b64, receiver_pub_b64)
    sender_nonce = base64.b64decode(sender_nonce_b64)
    receiver_nonce = base64.b64decode(receiver_nonce_b64)

    aes_key, iv = _derive_fidelius_key_and_iv(shared_secret, sender_nonce, receiver_nonce)
    ciphertext_and_tag = AESGCM(aes_key).encrypt(iv, payload_bytes, None)
    encrypted_b64 = base64.b64encode(ciphertext_and_tag).decode("utf-8")
    return encrypted_b64, checksum


def decrypt_health_data(
    encrypted_b64: str,
    receiver_priv_b64: str,
    receiver_nonce_b64: str,
    sender_pub_b64: str,
    sender_nonce_b64: str,
) -> str:
    """
    Decrypt encrypted data using HIU Curve25519 private key and HIP public key.
    Tries official ABDM Fidelius format first, with fallback to legacy local format.
    """
    try:
        raw_data = base64.b64decode(encrypted_b64)
    except Exception:
        return encrypted_b64

    if len(raw_data) < 16:
        return raw_data.decode("utf-8", errors="ignore")

    shared_secret = _compute_shared_secret(receiver_priv_b64, sender_pub_b64)
    sender_nonce = base64.b64decode(sender_nonce_b64)
    receiver_nonce = base64.b64decode(receiver_nonce_b64)

    aes_key, iv = _derive_fidelius_key_and_iv(shared_secret, sender_nonce, receiver_nonce)
    try:
        decrypted_bytes = AESGCM(aes_key).decrypt(iv, raw_data, None)
        return decrypted_bytes.decode("utf-8")
    except InvalidTag:
        # Legacy local fallback (12B prepended IV + 32B salt + custom info)
        if len(raw_data) >= 28:
            try:
                legacy_key = _derive_legacy_aes_key(shared_secret, sender_nonce, receiver_nonce)
                decrypted_bytes = AESGCM(legacy_key).decrypt(raw_data[:12], raw_data[12:], None)
                return decrypted_bytes.decode("utf-8")
            except InvalidTag:
                pass
        log.error("Fidelius Decryption failed (Invalid Tag / Corrupt Key Material)")
        raise ValueError("Data integrity verification failed: Unable to decrypt health record with HIU private key.")
