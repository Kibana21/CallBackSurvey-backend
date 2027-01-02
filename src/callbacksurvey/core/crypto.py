"""Context envelope encryption and keyed request fingerprints (ADR-018).

- Per-case random 256-bit DEK; AES-256-GCM over the RFC 8785 document; AAD binds the snapshot
  to its case, program version, schema hash and KEK id.
- DEK wrapped with the KEK by AES key wrap (RFC 3394).
- Fingerprint: HMAC-SHA-256 over RFC 8785 JSON; key id stored with each request.
Plaintext keys live only in process memory; nothing here logs or echoes key material.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Any

import rfc8785
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.keywrap import aes_key_unwrap, aes_key_wrap

from callbacksurvey.core.config import Settings, parse_key

AAD_VERSION = 1


def canonical(value: Any) -> bytes:
    return rfc8785.dumps(value)


@dataclass(frozen=True)
class SealedDocument:
    kek_id: str
    wrapped_dek: bytes
    nonce: bytes
    ciphertext: bytes
    aad_version: int = AAD_VERSION


class KeyUnavailableError(RuntimeError):
    pass


class Keyring:
    def __init__(self, kek: tuple[str, bytes], hmac_key: tuple[str, bytes]) -> None:
        self._kek_id, self._kek = kek
        self._hmac_id, self._hmac = hmac_key

    @classmethod
    def from_settings(cls, settings: Settings) -> Keyring:
        if settings.context_kek is None or settings.dedupe_hmac_key is None:
            raise KeyUnavailableError("context and dedupe keys are required")
        return cls(
            parse_key(settings.context_kek.get_secret_value()),
            parse_key(settings.dedupe_hmac_key.get_secret_value()),
        )

    @classmethod
    def ephemeral(cls) -> Keyring:
        """Per-process random keys for automated tests (never the developer's keys)."""
        return cls(("test-kek", os.urandom(32)), ("test-hmac", os.urandom(32)))

    @property
    def hmac_key_id(self) -> str:
        return self._hmac_id

    def fingerprint(self, value: Any, key_id: str | None = None) -> str:
        if key_id is not None and key_id != self._hmac_id:
            raise KeyUnavailableError("fingerprint key id not available")
        return hmac.new(self._hmac, canonical(value), hashlib.sha256).hexdigest()

    @staticmethod
    def aad(case_id: str, program_version_id: str, input_schema_hash: str, kek_id: str) -> bytes:
        return canonical(
            {
                "case_id": case_id,
                "program_version_id": program_version_id,
                "input_schema_hash": input_schema_hash,
                "kek_id": kek_id,
            }
        )

    def seal(
        self, document: Any, *, case_id: str, program_version_id: str, schema_hash: str
    ) -> SealedDocument:
        dek = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(12)
        aad = self.aad(case_id, program_version_id, schema_hash, self._kek_id)
        ciphertext = AESGCM(dek).encrypt(nonce, canonical(document), aad)
        return SealedDocument(self._kek_id, aes_key_wrap(self._kek, dek), nonce, ciphertext)

    def open(
        self, sealed: SealedDocument, *, case_id: str, program_version_id: str, schema_hash: str
    ) -> bytes:
        if sealed.kek_id != self._kek_id:
            raise KeyUnavailableError("key-encryption key not available")
        dek = aes_key_unwrap(self._kek, sealed.wrapped_dek)
        aad = self.aad(case_id, program_version_id, schema_hash, sealed.kek_id)
        return AESGCM(dek).decrypt(sealed.nonce, sealed.ciphertext, aad)

    # --- several documents under one data key (CP-04 runs; same primitives as above) ---------

    def new_data_key(self) -> tuple[str, bytes, bytes]:
        """(KEK id, wrapped data key, data key). The plain key lives only in process memory."""
        dek = AESGCM.generate_key(bit_length=256)
        return self._kek_id, aes_key_wrap(self._kek, dek), dek

    def unwrap_data_key(self, kek_id: str, wrapped_dek: bytes) -> bytes:
        if kek_id != self._kek_id:
            raise KeyUnavailableError("key-encryption key not available")
        return aes_key_unwrap(self._kek, wrapped_dek)


def seal_with(dek: bytes, document: Any, aad: dict[str, Any]) -> bytes:
    """AES-256-GCM over the RFC 8785 document under a data key; the 96-bit nonce is prefixed.
    `aad` binds the ciphertext to the row it belongs to."""
    nonce = os.urandom(12)
    return nonce + AESGCM(dek).encrypt(nonce, canonical(document), canonical(aad))


def open_with(dek: bytes, blob: bytes, aad: dict[str, Any]) -> Any:
    return json.loads(AESGCM(dek).decrypt(blob[:12], blob[12:], canonical(aad)))
