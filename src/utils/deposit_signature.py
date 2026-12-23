"""
Deposit signature check the way the consensus layer does it when a deposit creates a validator.

Spec: https://github.com/ethereum/consensus-specs/blob/master/specs/electra/beacon-chain.md#new-is_valid_deposit_signature
"""

import hashlib

DOMAIN_DEPOSIT = bytes.fromhex('03000000')
# Proof-of-possession ciphersuite the deposits are signed with
POP_DST = b'BLS_SIG_BLS12381G2_XMD:SHA-256_SSWU_RO_POP_'
# blst also accepts the uncompressed encodings (96 and 192 bytes) the consensus layer rejects
PUBKEY_LENGTH = 48
SIGNATURE_LENGTH = 96
WITHDRAWAL_CREDENTIALS_LENGTH = 32
FORK_VERSION_LENGTH = 4

_ZERO_CHUNK = bytes(32)


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def deposit_signing_root(
    pubkey: bytes, withdrawal_credentials: bytes, amount_gwei: int, genesis_fork_version: bytes
) -> bytes:
    """`compute_signing_root(DepositMessage, compute_domain(DOMAIN_DEPOSIT))` with the SSZ merkleization unrolled"""
    # Deposits are valid on any fork, so the domain takes the genesis fork version and a zero genesis validators root
    fork_data_root = _sha256(genesis_fork_version + bytes(28) + _ZERO_CHUNK)
    domain = DOMAIN_DEPOSIT + fork_data_root[:28]
    pubkey_root = _sha256(pubkey + bytes(16))
    amount_chunk = amount_gwei.to_bytes(8, 'little') + bytes(24)
    message_root = _sha256(_sha256(pubkey_root + withdrawal_credentials) + _sha256(amount_chunk + _ZERO_CHUNK))
    return _sha256(message_root + domain)


def verify_signing_root(pubkey: bytes, signing_root: bytes, signature: bytes) -> bool:
    if len(pubkey) != PUBKEY_LENGTH or len(signature) != SIGNATURE_LENGTH:
        return False
    # Imported here: a watcher with the deposit handler disabled runs without the bindings built
    import blst  # pylint: disable=import-outside-toplevel

    try:
        result = blst.P2_Affine(signature).core_verify(blst.P1_Affine(pubkey), True, signing_root, POP_DST)
    except (RuntimeError, ValueError):
        return False
    return result == blst.BLST_SUCCESS


def is_valid_deposit_signature(
    pubkey: bytes, withdrawal_credentials: bytes, amount_gwei: int, signature: bytes, genesis_fork_version: bytes
) -> bool:
    if len(genesis_fork_version) != FORK_VERSION_LENGTH:
        raise ValueError(f'Fork version must be {FORK_VERSION_LENGTH} bytes, got {len(genesis_fork_version)}')
    if len(withdrawal_credentials) != WITHDRAWAL_CREDENTIALS_LENGTH or not 0 <= amount_gwei < 2**64:
        return False
    signing_root = deposit_signing_root(pubkey, withdrawal_credentials, amount_gwei, genesis_fork_version)
    return verify_signing_root(pubkey, signing_root, signature)


# A mainnet deposit (slot 15883374), one of the vectors in tests/deposit_signature
_KNOWN_DEPOSIT = (
    bytes.fromhex('862e30cc29359758318628cf80b23647759414fc5a92f0b6fd47cb8d0966d4431a20ec0b40c4d35fbad6738cf9473a6b'),
    bytes.fromhex('010000000000000000000000116ba62f273a0859b9b29bbe4adc310c749a5e9f'),
    32_000_000_000,
    bytes.fromhex(
        'aec997f4d4a7042bbe3359b1db784e4fa4fb9222171a413d5557322c448795712f163396103f2a824ec5d07bfa3ba0f4'
        '12d89df9535c14c0490ec4ac08f4ccd311900df1995705ef6b1167c49e82a384b7a809da273a183b04e6d5861027b625'
    ),
    bytes(4),
)


def check_bindings() -> None:
    """Raises when blst can not be imported or does not tell a known deposit signature from a forged one"""
    try:
        import blst  # pylint: disable=import-outside-toplevel,unused-import
    except ImportError as e:
        raise RuntimeError('blst bindings are not installed, build them with scripts/build_blst.sh') from e
    pubkey, withdrawal_credentials, amount, signature, fork_version = _KNOWN_DEPOSIT
    valid = is_valid_deposit_signature(pubkey, withdrawal_credentials, amount, signature, fork_version)
    forged = is_valid_deposit_signature(pubkey, withdrawal_credentials, amount + 1, signature, fork_version)
    if not valid or forged:
        raise RuntimeError('blst bindings do not verify a known deposit signature, rebuild them')


def is_valid_deposit_signature_hex(
    pubkey: str, withdrawal_credentials: str, amount_gwei: int | str, signature: str, genesis_fork_version: bytes
) -> bool:
    """The same check over the 0x-prefixed hex strings of the beacon API; a value that does not decode is invalid"""
    try:
        decoded = [bytes.fromhex(value.removeprefix('0x')) for value in (pubkey, withdrawal_credentials, signature)]
    except ValueError:
        return False
    return is_valid_deposit_signature(decoded[0], decoded[1], int(amount_gwei), decoded[2], genesis_fork_version)
