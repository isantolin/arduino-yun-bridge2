"""SIL-2 stateful and property-based verification for link-layer AEAD security."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import hypothesis.stateful as h_stateful
import pytest
from hypothesis import given
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule
from mcubridge.protocol import protocol
from mcubridge.security.security import LinkCipher, derive_link_keys

run_state_machine_as_test: Callable[[type[RuleBasedStateMachine]], None] = cast(
    Any, h_stateful
).run_state_machine_as_test

_FIXED_SECRET = b"0123456789abcdef0123456789abcdef"
_HOST_NONCE = b"\x01" * protocol.HANDSHAKE_NONCE_LENGTH
_MCU_NONCE = b"\x02" * protocol.HANDSHAKE_NONCE_LENGTH


@dataclass(frozen=True)
class _EncryptedFrame:
    address: int
    envelope: bytes
    plaintext: bytes
    counter: int


class LinkCipherStateMachine(RuleBasedStateMachine):
    """Stateful model verifying anti-replay, AAD binding, and confidentiality."""

    host_frames: Bundle[_EncryptedFrame] = Bundle("host_frames")
    mcu_frames: Bundle[_EncryptedFrame] = Bundle("mcu_frames")

    def __init__(self) -> None:
        super().__init__()
        host_to_mcu, mcu_to_host = derive_link_keys(_FIXED_SECRET, _HOST_NONCE, _MCU_NONCE)
        self.host_cipher = LinkCipher(host_to_mcu, mcu_to_host)
        self.mcu_cipher = LinkCipher(mcu_to_host, host_to_mcu)
        self.host_tx_model = 0
        self.mcu_tx_model = 0
        self.mcu_rx_model = 0
        self.host_rx_model = 0

    @rule(
        target=host_frames,
        address=st.integers(min_value=0, max_value=0xFF),
        plaintext=st.binary(min_size=0, max_size=256),
    )
    def host_encrypt(self, address: int, plaintext: bytes) -> _EncryptedFrame:
        envelope = self.host_cipher.encrypt(address, plaintext)
        self.host_tx_model += 1
        assert len(envelope) >= protocol.AEAD_COUNTER_SIZE + protocol.AEAD_TAG_SIZE + len(plaintext)
        return _EncryptedFrame(
            address=address,
            envelope=envelope,
            plaintext=plaintext,
            counter=self.host_tx_model,
        )

    @rule(frame=host_frames)
    def mcu_decrypt_or_reject_replay(self, frame: _EncryptedFrame) -> None:
        if frame.counter <= self.mcu_rx_model:
            with pytest.raises(ValueError, match="replayed"):
                self.mcu_cipher.decrypt(frame.address, frame.envelope)
            return
        plaintext = self.mcu_cipher.decrypt(frame.address, frame.envelope)
        assert plaintext == frame.plaintext
        self.mcu_rx_model = frame.counter

    @rule(
        frame=host_frames,
        byte_offset=st.integers(min_value=0, max_value=512),
        xor_mask=st.integers(min_value=1, max_value=0xFF),
    )
    def mcu_rejects_tampered_frame(self, frame: _EncryptedFrame, byte_offset: int, xor_mask: int) -> None:
        tampered = bytearray(frame.envelope)
        idx = byte_offset % len(tampered)
        tampered[idx] ^= xor_mask
        prev_rx = self.mcu_rx_model
        with pytest.raises(ValueError, match="link AEAD frame"):
            self.mcu_cipher.decrypt(frame.address, bytes(tampered))
        assert self.mcu_rx_model == prev_rx

    @rule(
        frame=host_frames,
        delta=st.integers(min_value=1, max_value=0xFE),
    )
    def mcu_rejects_wrong_address(self, frame: _EncryptedFrame, delta: int) -> None:
        wrong_address = (frame.address + delta) & 0xFF
        prev_rx = self.mcu_rx_model
        with pytest.raises(ValueError, match="link AEAD frame"):
            self.mcu_cipher.decrypt(wrong_address, frame.envelope)
        assert self.mcu_rx_model == prev_rx

    @rule(
        target=mcu_frames,
        address=st.integers(min_value=0, max_value=0xFF),
        plaintext=st.binary(min_size=0, max_size=256),
    )
    def mcu_encrypt(self, address: int, plaintext: bytes) -> _EncryptedFrame:
        envelope = self.mcu_cipher.encrypt(address, plaintext)
        self.mcu_tx_model += 1
        return _EncryptedFrame(
            address=address,
            envelope=envelope,
            plaintext=plaintext,
            counter=self.mcu_tx_model,
        )

    @rule(frame=mcu_frames)
    def host_decrypt_or_reject_replay(self, frame: _EncryptedFrame) -> None:
        if frame.counter <= self.host_rx_model:
            with pytest.raises(ValueError, match="replayed"):
                self.host_cipher.decrypt(frame.address, frame.envelope)
            return
        plaintext = self.host_cipher.decrypt(frame.address, frame.envelope)
        assert plaintext == frame.plaintext
        self.host_rx_model = frame.counter

    @invariant()
    def verify_monotonic_counters(self) -> None:
        assert self.host_tx_model >= self.mcu_rx_model
        assert self.mcu_tx_model >= self.host_rx_model


def test_link_cipher_state_machine() -> None:
    """Run stateful property tests for LinkCipher session anti-replay and AEAD."""
    run_state_machine_as_test(LinkCipherStateMachine)


@given(
    secret=st.binary(min_size=1, max_size=64),
    host_nonce=st.binary(min_size=protocol.HANDSHAKE_NONCE_LENGTH, max_size=protocol.HANDSHAKE_NONCE_LENGTH),
    mcu_nonce=st.binary(min_size=protocol.HANDSHAKE_NONCE_LENGTH, max_size=protocol.HANDSHAKE_NONCE_LENGTH),
)
def test_derive_link_keys_determinism_and_separation(
    secret: bytes,
    host_nonce: bytes,
    mcu_nonce: bytes,
) -> None:
    k1 = derive_link_keys(secret, host_nonce, mcu_nonce)
    k2 = derive_link_keys(secret, host_nonce, mcu_nonce)
    assert k1 == k2
    assert len(k1[0]) == protocol.AEAD_KEY_SIZE
    assert len(k1[1]) == protocol.AEAD_KEY_SIZE
    assert k1[0] != k1[1]


@given(
    secret=st.binary(min_size=1, max_size=64),
    host_nonce=st.binary(min_size=protocol.HANDSHAKE_NONCE_LENGTH, max_size=protocol.HANDSHAKE_NONCE_LENGTH),
    mcu_nonce=st.binary(min_size=protocol.HANDSHAKE_NONCE_LENGTH, max_size=protocol.HANDSHAKE_NONCE_LENGTH),
    bit_index=st.integers(min_value=0, max_value=protocol.HANDSHAKE_NONCE_LENGTH - 1),
    xor_mask=st.integers(min_value=1, max_value=0xFF),
)
def test_derive_link_keys_nonce_sensitivity(
    secret: bytes,
    host_nonce: bytes,
    mcu_nonce: bytes,
    bit_index: int,
    xor_mask: int,
) -> None:
    base_keys = derive_link_keys(secret, host_nonce, mcu_nonce)
    mutated_mcu = bytearray(mcu_nonce)
    mutated_mcu[bit_index] ^= xor_mask
    other_keys = derive_link_keys(secret, host_nonce, bytes(mutated_mcu))
    assert base_keys != other_keys


@given(
    bad_nonce=st.binary(min_size=0, max_size=protocol.HANDSHAKE_NONCE_LENGTH * 2).filter(
        lambda b: len(b) != protocol.HANDSHAKE_NONCE_LENGTH
    ),
    valid_nonce=st.binary(min_size=protocol.HANDSHAKE_NONCE_LENGTH, max_size=protocol.HANDSHAKE_NONCE_LENGTH),
)
def test_derive_link_keys_rejects_invalid_inputs(bad_nonce: bytes, valid_nonce: bytes) -> None:
    with pytest.raises(ValueError, match="empty"):
        derive_link_keys(b"", valid_nonce, valid_nonce)
    with pytest.raises(ValueError, match="invalid length"):
        derive_link_keys(b"secret", bad_nonce, valid_nonce)
    with pytest.raises(ValueError, match="invalid length"):
        derive_link_keys(b"secret", valid_nonce, bad_nonce)


@given(bad_addr=st.one_of(st.integers(max_value=-1), st.integers(min_value=256, max_value=4096)))
def test_link_cipher_rejects_out_of_range_address(bad_addr: int) -> None:
    cipher = LinkCipher.for_host(_FIXED_SECRET, _HOST_NONCE, _MCU_NONCE)
    with pytest.raises(ValueError, match="out of range"):
        cipher.encrypt(bad_addr, b"payload")
    with pytest.raises(ValueError, match="out of range"):
        cipher.decrypt(bad_addr, b"\x00" * (protocol.AEAD_COUNTER_SIZE + protocol.AEAD_TAG_SIZE))
