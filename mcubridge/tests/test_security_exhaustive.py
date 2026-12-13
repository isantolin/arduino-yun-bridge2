"""
This file is part of Arduino MCU Ecosystem v2.
Copyright (C) 2025-2026 Ignacio Santolin and contributors
"""

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pytest_mock import MockerFixture

from mcubridge.protocol import protocol
from mcubridge.security.security import LinkCipher, derive_link_keys, verify_crypto_integrity


def test_verify_crypto_integrity_success() -> None:
    """Verify cryptographic Known Answer Tests (KAT) pass."""
    assert verify_crypto_integrity() is True


def test_link_cipher_directional_round_trip() -> None:
    secret = b"link shared secret"
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    host_to_mcu, mcu_to_host = derive_link_keys(secret, nonce, bytes(range(16, 32)))
    host = LinkCipher(host_to_mcu, mcu_to_host)
    mcu = LinkCipher(mcu_to_host, host_to_mcu)

    host_envelope = host.encrypt(protocol.HDLC_ADDRESS_RPC, b"host request")
    assert host_envelope[: protocol.AEAD_COUNTER_SIZE] == b"\x00" * 7 + b"\x01"
    assert mcu.decrypt(protocol.HDLC_ADDRESS_RPC, host_envelope) == b"host request"

    mcu_envelope = mcu.encrypt(protocol.HDLC_ADDRESS_CONSOLE, b"MCU output")
    assert host.decrypt(protocol.HDLC_ADDRESS_CONSOLE, mcu_envelope) == b"MCU output"


def test_link_cipher_authentication_failure_does_not_advance_receive_counter() -> None:
    secret = b"link shared secret"
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    host_to_mcu, mcu_to_host = derive_link_keys(secret, nonce, bytes(range(16, 32)))
    host = LinkCipher(host_to_mcu, mcu_to_host)
    mcu = LinkCipher(mcu_to_host, host_to_mcu)
    envelope = host.encrypt(protocol.HDLC_ADDRESS_RPC, b"request")

    with pytest.raises(ValueError, match="authentication failed"):
        mcu.decrypt(protocol.HDLC_ADDRESS_CONSOLE, envelope)
    assert mcu.decrypt(protocol.HDLC_ADDRESS_RPC, envelope) == b"request"


def test_link_cipher_rejects_replay_and_truncated_frames() -> None:
    secret = b"link shared secret"
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    host_to_mcu, mcu_to_host = derive_link_keys(secret, nonce, bytes(range(16, 32)))
    host = LinkCipher(host_to_mcu, mcu_to_host)
    mcu = LinkCipher(mcu_to_host, host_to_mcu)
    envelope = host.encrypt(protocol.HDLC_ADDRESS_RPC, b"request")

    assert mcu.decrypt(protocol.HDLC_ADDRESS_RPC, envelope) == b"request"
    with pytest.raises(ValueError, match="replayed"):
        mcu.decrypt(protocol.HDLC_ADDRESS_RPC, envelope)
    with pytest.raises(ValueError, match="truncated"):
        mcu.decrypt(protocol.HDLC_ADDRESS_RPC, b"\x00" * (protocol.AEAD_COUNTER_SIZE - 1))


def test_link_key_derivation_rejects_empty_secret() -> None:
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    with pytest.raises(ValueError, match="shared secret is empty"):
        derive_link_keys(b"", nonce, bytes(range(16, 32)))


def test_link_keys_bind_mcu_nonce() -> None:
    """Replaying a host nonce with a fresh MCU nonce must yield new keys (ADR-0005)."""
    secret = b"shared-secret-key"
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    first = derive_link_keys(secret, nonce, bytes(range(16, 32)))
    replay = derive_link_keys(secret, nonce, bytes(range(32, 48)))
    assert first[0] != replay[0]
    assert first[1] != replay[1]


@given(
    tx_key=st.binary(max_size=64),
    rx_key=st.binary(max_size=64),
)
def test_link_cipher_rejects_invalid_key_lengths(tx_key: bytes, rx_key: bytes) -> None:
    if len(tx_key) == protocol.AEAD_KEY_SIZE and len(rx_key) == protocol.AEAD_KEY_SIZE:
        cipher = LinkCipher(tx_key, rx_key)
        assert isinstance(cipher, LinkCipher)
    else:
        with pytest.raises(ValueError, match="keys have an invalid length"):
            LinkCipher(tx_key, rx_key)


@given(address=st.one_of(st.integers(min_value=-1000, max_value=-1), st.integers(min_value=256, max_value=10000)))
def test_link_cipher_rejects_invalid_address(address: int) -> None:
    key = b"\x00" * protocol.AEAD_KEY_SIZE
    cipher = LinkCipher(key, key)
    with pytest.raises(ValueError, match="address is out of range"):
        cipher.encrypt(address, b"request")


@pytest.mark.parametrize(
    ("target", "kwargs"),
    [
        ("cryptography.hazmat.primitives.hashes.Hash.finalize", {"return_value": b"bad_sha"}),
        ("cryptography.hazmat.primitives.hmac.HMAC.finalize", {"return_value": b"bad_hmac"}),
        ("cryptography.hazmat.primitives.ciphers.aead.ChaCha20Poly1305.encrypt", {"return_value": b"short"}),
        ("cryptography.hazmat.primitives.ciphers.aead.ChaCha20Poly1305.encrypt", {"return_value": b"x" * 20}),
        (
            "cryptography.hazmat.primitives.ciphers.aead.ChaCha20Poly1305.encrypt",
            {"side_effect": ValueError("corrupt")},
        ),
    ],
)
def test_verify_crypto_integrity_failure_branches(mocker: MockerFixture, target: str, kwargs: dict[str, Any]) -> None:
    """Verify KAT branch failure paths in verify_crypto_integrity using mocker.patch. [SIL-2]"""
    mocker.patch(target, **kwargs)
    assert not verify_crypto_integrity()


@given(
    secret=st.binary(min_size=1, max_size=128),
    host_nonce=st.binary(min_size=protocol.HANDSHAKE_NONCE_LENGTH, max_size=protocol.HANDSHAKE_NONCE_LENGTH),
    mcu_nonce=st.binary(min_size=16, max_size=16),
    payload=st.binary(max_size=512),
    address=st.sampled_from([protocol.HDLC_ADDRESS_RPC, protocol.HDLC_ADDRESS_CONSOLE]),
)
def test_link_cipher_property_round_trip(
    secret: bytes, host_nonce: bytes, mcu_nonce: bytes, payload: bytes, address: int
) -> None:
    """Every valid secret/nonce/payload tuple round-trips without changing bytes."""
    tx_key, rx_key = derive_link_keys(secret, host_nonce, mcu_nonce)
    sender = LinkCipher(tx_key, rx_key)
    receiver = LinkCipher(rx_key, tx_key)
    envelope = sender.encrypt(address, payload)
    assert receiver.decrypt(address, envelope) == payload


@given(
    host_nonce=st.binary(max_size=protocol.HANDSHAKE_NONCE_LENGTH * 2),
    mcu_nonce=st.binary(max_size=protocol.HANDSHAKE_NONCE_LENGTH * 2),
)
def test_link_key_derivation_rejects_invalid_nonce_lengths_property(host_nonce: bytes, mcu_nonce: bytes) -> None:
    if (
        len(host_nonce) == protocol.HANDSHAKE_NONCE_LENGTH
        and len(mcu_nonce) == protocol.HANDSHAKE_NONCE_LENGTH
    ):
        tx_key, rx_key = derive_link_keys(b"non-empty-secret", host_nonce, mcu_nonce)
        assert len(tx_key) == protocol.AEAD_KEY_SIZE
        assert len(rx_key) == protocol.AEAD_KEY_SIZE
    else:
        with pytest.raises(ValueError, match="nonce has an invalid length"):
            derive_link_keys(b"non-empty-secret", host_nonce, mcu_nonce)
