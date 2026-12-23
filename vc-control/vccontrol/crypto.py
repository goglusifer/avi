"""Encryption of device passwords and hashing of app passwords and tokens."""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024}


def write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(handle, "wb") as file:
        file.write(data)


def create_key(path: Path) -> None:
    write_private(path, AESGCM.generate_key(bit_length=256).hex().encode() + b"\n")


class Vault:
    """AES-256-GCM. The device id is bound in, so a stored value cannot be moved to another device."""

    def __init__(self, key: bytes):
        self._aes = AESGCM(key)

    @classmethod
    def from_file(cls, path: Path) -> Vault:
        return cls(bytes.fromhex(path.read_text().strip()))

    def encrypt(self, device_id: int, text: str) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._aes.encrypt(nonce, text.encode(), f"device:{device_id}".encode())

    def decrypt(self, device_id: int, blob: bytes) -> str:
        try:
            return self._aes.decrypt(blob[:12], blob[12:], f"device:{device_id}".encode()).decode()
        except InvalidTag:
            raise ValueError("The stored password cannot be read with this encryption key.") from None


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return f"{salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT).hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt, _, digest = stored.partition("$")
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    return hmac.compare_digest(actual.hex(), digest)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
