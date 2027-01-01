"""Covers ADR-018 / AC-F002-010 (fingerprint), AC-F003-010 (decryption fidelity): unit level."""

from __future__ import annotations

import base64
import hashlib
import os
from typing import Any

import pytest
import rfc8785
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.keywrap import InvalidUnwrap

from callbacksurvey.core.config import parse_key
from callbacksurvey.core.crypto import Keyring, KeyUnavailableError, SealedDocument

DOC: dict[str, Any] = {
    "variables": {"customer": {"name": "Synthetic"}, "amount": "800.00"},
    "phone_number": "+6580000001",
}


def test_seal_and_open_roundtrip_binds_aad() -> None:
    k = Keyring.ephemeral()
    sealed = k.seal(DOC, case_id="c1", program_version_id="p1", schema_hash="h1")
    assert b"Synthetic" not in sealed.ciphertext
    plain = k.open(sealed, case_id="c1", program_version_id="p1", schema_hash="h1")
    assert plain == rfc8785.dumps(DOC)
    with pytest.raises(InvalidTag):
        k.open(sealed, case_id="c2", program_version_id="p1", schema_hash="h1")
    other = Keyring.ephemeral()
    with pytest.raises(InvalidUnwrap):  # a different KEK cannot unwrap the DEK
        other.open(sealed, case_id="c1", program_version_id="p1", schema_hash="h1")


def test_per_case_keys_and_nonces_differ() -> None:
    k = Keyring.ephemeral()
    a = k.seal(DOC, case_id="c", program_version_id="p", schema_hash="h")
    b = k.seal(DOC, case_id="c", program_version_id="p", schema_hash="h")
    assert a.wrapped_dek != b.wrapped_dek
    assert a.nonce != b.nonce
    assert a.ciphertext != b.ciphertext


def test_fingerprint_is_keyed_canonical_hmac() -> None:
    k = Keyring.ephemeral()
    reordered = {"phone_number": DOC["phone_number"], "variables": DOC["variables"]}
    assert k.fingerprint(DOC) == k.fingerprint(reordered)
    assert k.fingerprint(DOC) != hashlib.sha256(rfc8785.dumps(DOC)).hexdigest()
    assert k.fingerprint(DOC) != Keyring.ephemeral().fingerprint(DOC)
    with pytest.raises(KeyUnavailableError):
        k.fingerprint(DOC, key_id="retired-key")


@pytest.mark.parametrize(
    "raw",
    [
        "nocolon",
        "UPPER:" + base64.b64encode(os.urandom(32)).decode(),
        "k:not-base64!",
        "k:" + base64.b64encode(os.urandom(16)).decode(),
    ],
)
def test_key_format_rejected_without_echo(raw: str) -> None:
    with pytest.raises(ValueError, match="key") as exc:
        parse_key(raw)
    assert raw.split(":")[-1] not in str(exc.value) or ":" not in raw


def test_wrong_kek_id_unavailable() -> None:
    k = Keyring.ephemeral()
    sealed = k.seal(DOC, case_id="c", program_version_id="p", schema_hash="h")
    foreign = SealedDocument("other-kek", sealed.wrapped_dek, sealed.nonce, sealed.ciphertext)
    with pytest.raises(KeyUnavailableError):
        k.open(foreign, case_id="c", program_version_id="p", schema_hash="h")
