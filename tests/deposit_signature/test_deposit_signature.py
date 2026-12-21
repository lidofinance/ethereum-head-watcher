import json
import sys
from pathlib import Path

import blst
import pytest

from src.handlers.deposit import DepositHandler
from src.utils import deposit_signature
from src.utils.deposit_signature import (
    POP_DST,
    check_bindings,
    deposit_signing_root,
    is_valid_deposit_signature,
    is_valid_deposit_signature_hex,
    verify_signing_root,
)

VECTORS = json.loads((Path(__file__).parent / 'vectors.json').read_text())
MAINNET = bytes.fromhex('00000000')
HOODI = bytes.fromhex('10000910')
LIDO_WC = bytes.fromhex('010000000000000000000000b9d7934878b5fb9610b3fe8a5e441e8fad7e293f')


@pytest.mark.parametrize('vector', VECTORS['deposits'], ids=lambda v: v['name'])
def test_deposit_vectors(vector):
    valid = is_valid_deposit_signature(
        bytes.fromhex(vector['pk']),
        bytes.fromhex(vector['wc']),
        vector['amount'],
        bytes.fromhex(vector['sig']),
        bytes.fromhex(vector['gfv']),
    )
    assert valid == vector['expected']


@pytest.mark.parametrize('vector', VECTORS['signing_roots'], ids=lambda v: v['name'])
def test_signing_root_vectors(vector):
    valid = verify_signing_root(bytes.fromhex(vector['pk']), bytes.fromhex(vector['msg']), bytes.fromhex(vector['sig']))
    assert valid == vector['expected']


def sign(secret: bytes, wc: bytes, amount: int, fork_version: bytes) -> tuple[blst.SecretKey, bytes, bytes]:
    sk = blst.SecretKey()
    sk.keygen(secret)
    pubkey = blst.P1(sk).compress()
    root = deposit_signing_root(pubkey, wc, amount, fork_version)
    return sk, pubkey, blst.P2().hash_to(root, POP_DST).sign_with(sk).compress()


def test_own_deposit_is_valid_on_its_network_only():
    _, pubkey, signature = sign(b'\x01' * 32, LIDO_WC, 32 * 10**9, HOODI)

    assert is_valid_deposit_signature(pubkey, LIDO_WC, 32 * 10**9, signature, HOODI)
    assert not is_valid_deposit_signature(pubkey, LIDO_WC, 32 * 10**9, signature, MAINNET)


def test_uncompressed_encodings_are_rejected():
    """blst parses the uncompressed forms too; the consensus layer takes 48 and 96 bytes only"""
    sk, pubkey, signature = sign(b'\x02' * 32, LIDO_WC, 10**9, MAINNET)
    root = deposit_signing_root(pubkey, LIDO_WC, 10**9, MAINNET)

    assert verify_signing_root(pubkey, root, signature)
    assert not verify_signing_root(blst.P1(sk).serialize(), root, signature)
    assert not verify_signing_root(pubkey, root, blst.P2().hash_to(root, POP_DST).sign_with(sk).serialize())


def test_withdrawal_credentials_of_wrong_length_are_rejected():
    _, pubkey, signature = sign(b'\x03' * 32, LIDO_WC, 10**9, MAINNET)

    assert not is_valid_deposit_signature(pubkey, LIDO_WC[:31], 10**9, signature, MAINNET)


def test_fork_version_of_wrong_length_is_a_bug():
    with pytest.raises(ValueError):
        is_valid_deposit_signature(b'', LIDO_WC, 0, b'', b'\x00')


def test_hex_input():
    _, pubkey, signature = sign(b'\x04' * 32, LIDO_WC, 10**9, MAINNET)

    assert is_valid_deposit_signature_hex(
        '0x' + pubkey.hex(), '0x' + LIDO_WC.hex(), '1000000000', '0x' + signature.hex(), MAINNET
    )
    assert not is_valid_deposit_signature_hex('0x' + pubkey.hex(), '0x' + LIDO_WC.hex(), '1000000000', '0xzz', MAINNET)
    assert not is_valid_deposit_signature_hex('0x' + pubkey.hex(), '0x' + LIDO_WC.hex(), '1000000000', '0x', MAINNET)


def test_startup_check_uses_a_valid_vector():
    pubkey, wc, amount, signature, fork_version = deposit_signature._KNOWN_DEPOSIT  # pylint: disable=protected-access
    vector = VECTORS['deposits'][0]

    assert vector['expected']
    assert (pubkey.hex(), wc.hex(), amount, signature.hex(), fork_version.hex()) == (
        vector['pk'],
        vector['wc'],
        vector['amount'],
        vector['sig'],
        vector['gfv'],
    )
    check_bindings()


def test_handler_does_not_start_without_bindings(monkeypatch):
    monkeypatch.setitem(sys.modules, 'blst', None)

    with pytest.raises(RuntimeError, match='blst bindings are not installed'):
        DepositHandler()


@pytest.mark.parametrize('verdict', [True, False])
def test_handler_does_not_start_with_bindings_that_do_not_verify(monkeypatch, verdict):
    monkeypatch.setattr(deposit_signature, 'verify_signing_root', lambda *_: verdict)

    with pytest.raises(RuntimeError, match='blst bindings do not verify a known deposit signature'):
        DepositHandler()
