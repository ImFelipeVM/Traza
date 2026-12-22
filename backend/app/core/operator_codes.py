"""Operator codes: generation, reversible encryption and keyed lookup digests.

An Operator code is shown to authorized administrators at any time, so it is stored
encrypted (AES-256-GCM) rather than hashed. Looking it up at sign-in and keeping it
unique per Factory uses a separate keyed digest (HMAC-SHA256), so the database
never holds the code in plain text and never holds a value that can be brute
forced without the server's keys.

Two independent key sets live outside PostgreSQL and outside the repository, in the
process environment. Each variable holds one or more ``id:base64`` entries, comma
separated; the first entry is the active one and the others only decrypt or
verify (key rotation). Messages here never contain key material or codes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENCRYPTION_KEYS_ENV = "TRAZA_CODE_ENC_KEYS"
INDEX_KEYS_ENV = "TRAZA_CODE_INDEX_KEYS"
CODE_DIGITS = 8
_KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
_NONCE_BYTES = 12


class CodeKeyError(RuntimeError):
    """Operator code keys are missing, malformed or do not match stored data."""


@dataclass(frozen=True)
class KeySet:
    active_id: str
    keys: Mapping[str, bytes]


@dataclass(frozen=True)
class CodeKeys:
    encryption: KeySet
    index: KeySet


def _decode_strict(variable: str, position: int, encoded: str) -> bytes:
    """URL-safe base64 of exactly 32 bytes; anything else, trailing junk included, is refused."""
    text = encoded.strip()
    try:
        key = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise CodeKeyError(f"{variable} entry {position} is not valid base64") from None
    # urlsafe_b64decode silently drops characters outside the alphabet: re-encode and compare.
    if base64.urlsafe_b64encode(key).decode("ascii").rstrip("=") != text.rstrip("="):
        raise CodeKeyError(f"{variable} entry {position} is not valid base64")
    if len(key) != 32:
        raise CodeKeyError(f"{variable} entry {position} must decode to 32 bytes")
    if len(set(key)) == 1:
        raise CodeKeyError(f"{variable} entry {position} is a degenerate key")
    return key


def _parse_key_set(variable: str, environ: Mapping[str, str]) -> KeySet:
    raw = (environ.get(variable) or "").strip()
    if not raw:
        raise CodeKeyError(f"{variable} is not configured")
    keys: dict[str, bytes] = {}
    for position, entry in enumerate(raw.split(","), start=1):
        key_id, separator, encoded = entry.strip().partition(":")
        if not separator or not _KEY_ID.fullmatch(key_id) or key_id in keys:
            raise CodeKeyError(f"{variable} entry {position} is malformed")
        key = _decode_strict(variable, position, encoded)
        if key in keys.values():
            raise CodeKeyError(f"{variable} entry {position} repeats another key of the same set")
        keys[key_id] = key
    return KeySet(active_id=next(iter(keys)), keys=keys)


def load_code_keys(environ: Mapping[str, str] | None = None) -> CodeKeys:
    """Parse both key sets; raise CodeKeyError without echoing any value."""
    values = os.environ if environ is None else environ
    loaded = CodeKeys(
        encryption=_parse_key_set(ENCRYPTION_KEYS_ENV, values),
        index=_parse_key_set(INDEX_KEYS_ENV, values),
    )
    # One key must never do both jobs: the digest would then say something about the cipher key.
    if set(loaded.encryption.keys.values()) & set(loaded.index.keys.values()):
        raise CodeKeyError("The encryption and index key sets share a key; they must be different")
    return loaded


_cached: CodeKeys | None = None


def code_keys() -> CodeKeys:
    global _cached
    if _cached is None:
        _cached = load_code_keys()
    return _cached


def reset_code_keys_cache() -> None:
    """Forget the parsed keys (tests and the rotation tool change the environment)."""
    global _cached
    _cached = None


def validate_code_keys() -> None:
    """Fail fast and clearly at start-up when the keys are not usable."""
    reset_code_keys_cache()
    code_keys()


def generate_operator_code() -> str:
    return f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"


def normalize_code(code: str) -> str:
    return code.strip()


def _digest(key: bytes, purpose: str, factory_id: UUID, value: str) -> bytes:
    return hmac.new(key, f"{purpose}:{factory_id}:{value}".encode("utf-8"), hashlib.sha256).digest()


def code_index(factory_id: UUID, code: str) -> tuple[str, bytes]:
    """Digest of a code under the active index key, with that key's identifier."""
    keys = code_keys().index
    return keys.active_id, _digest(keys.keys[keys.active_id], "code", factory_id, normalize_code(code))


def candidate_code_indexes(factory_id: UUID, code: str) -> list[tuple[str, bytes]]:
    """Digests under every configured index key, so sign-in works during a rotation."""
    keys = code_keys().index
    value = normalize_code(code)
    return [(key_id, _digest(key, "code", factory_id, value)) for key_id, key in keys.keys.items()]


def unknown_code_fingerprint(factory_id: UUID, code: str) -> str:
    """Keyed fingerprint of a code that matches no Operator, for the throttle table."""
    keys = code_keys().index
    key = keys.keys[keys.active_id]
    return _digest(key, "unknown", factory_id, normalize_code(code)).hex()


def unknown_code_tag(factory_id: UUID, code: str) -> int:
    """Two bytes of a keyed digest: lets events show repetition, never the code."""
    keys = code_keys().index
    digest = _digest(keys.keys[keys.active_id], "tag", factory_id, normalize_code(code))
    return int.from_bytes(digest[:2], "big") - 32768


def _associated_data(factory_id: UUID, operator_id: UUID) -> bytes:
    return f"{factory_id}:{operator_id}".encode("ascii")


def encrypt_code(factory_id: UUID, operator_id: UUID, code: str) -> tuple[str, bytes]:
    """Return (key id, nonce || ciphertext || tag) bound to this Factory and Operator."""
    keys = code_keys().encryption
    nonce = secrets.token_bytes(_NONCE_BYTES)
    sealed = AESGCM(keys.keys[keys.active_id]).encrypt(
        nonce, normalize_code(code).encode("utf-8"), _associated_data(factory_id, operator_id)
    )
    return keys.active_id, nonce + sealed


def decrypt_code(factory_id: UUID, operator_id: UUID, key_id: str, blob: bytes) -> str:
    keys = code_keys().encryption
    key = keys.keys.get(key_id)
    if key is None:
        raise CodeKeyError("The encryption key that sealed this code is not configured")
    try:
        opened = AESGCM(key).decrypt(
            bytes(blob[:_NONCE_BYTES]), bytes(blob[_NONCE_BYTES:]),
            _associated_data(factory_id, operator_id),
        )
    except InvalidTag:
        raise CodeKeyError("An Operator code could not be decrypted with the configured key") from None
    return opened.decode("utf-8")


def seal_new_code(factory_id: UUID, operator_id: UUID, code: str) -> dict[str, object]:
    """Column values for an Operator row and for its first ledger row, from a plain code.

    The Operator id must already exist: it is part of what the ciphertext is bound to.
    """
    enc_key_id, blob = encrypt_code(factory_id, operator_id, code)
    index_key_id, digest = code_index(factory_id, code)
    return {
        "code_enc_key_id": enc_key_id, "code_ciphertext": blob,
        "index_key_id": index_key_id, "code_index": digest,
    }
