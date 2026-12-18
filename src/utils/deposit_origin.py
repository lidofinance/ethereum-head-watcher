"""
Which deposits of a block were made by Lido.

Anyone can deposit with Lido withdrawal credentials. Every Lido deposit, initial or top-up, is made by the StakingRouter,
which logs in the same transaction: checked on 950 mainnet transactions over 120 days and 37 Hoodi ones over 30 days.
"""

from dataclasses import dataclass
from typing import Any, Optional

from web3 import Web3

from src.providers.consensus.typings import DepositRequest

# keccak256('DepositEvent(bytes,bytes,bytes,bytes,bytes)')
DEPOSIT_EVENT_TOPIC = '0x649bbc62d0e31342afea4e5cd82d4049e7e1ee912fc0889aa790803be39038c5'


@dataclass(frozen=True)
class DepositLogSources:
    deposit_contract: str
    staking_router: str


class DepositOriginUnknown(Exception):
    pass


def _hex(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return '0x' + bytes(value).hex()
    return str(value).lower()


def _abi_bytes(data: bytes, position: int) -> bytes:
    """`bytes` argument number `position` of ABI-encoded event data"""
    offset = int.from_bytes(data[32 * position : 32 * position + 32], 'big')
    length = int.from_bytes(data[offset : offset + 32], 'big')
    return data[offset + 32 : offset + 32 + length]


def _decode_deposit_event(data: bytes) -> DepositRequest:
    pubkey, withdrawal_credentials, amount, signature, index = (_abi_bytes(data, i) for i in range(5))
    return DepositRequest(
        pubkey='0x' + pubkey.hex(),
        withdrawal_credentials='0x' + withdrawal_credentials.hex(),
        amount=str(int.from_bytes(amount, 'little')),
        signature='0x' + signature.hex(),
        index=str(int.from_bytes(index, 'little')),
    )


def _same(request: DepositRequest, event: DepositRequest) -> bool:
    return (
        request.pubkey.lower() == event.pubkey
        and request.withdrawal_credentials.lower() == event.withdrawal_credentials
        and int(request.amount) == int(event.amount)
        and request.signature.lower() == event.signature
        and int(request.index) == int(event.index)
    )


def deposits_made_by_lido(
    web3, sources: DepositLogSources, el_block_hash: Optional[str], deposits: list[DepositRequest]
) -> list[DepositRequest]:
    """
    The deposits made in a transaction that has a StakingRouter log. One `eth_getLogs` by block hash.

    Every deposit request comes from a deposit contract log of its EL block, so a deposit without one means the logs
    are of another block or incomplete: a node may answer an unknown block hash with an empty list.
    """
    if not el_block_hash:
        raise DepositOriginUnknown('the EL block of the deposits is unknown')

    # The beacon API spells addresses in lower case, web3 takes checksummed ones only
    addresses = [Web3.to_checksum_address(a) for a in (sources.deposit_contract, sources.staking_router)]
    logs = web3.eth.get_logs({'blockHash': el_block_hash, 'address': addresses})

    deposit_contract, staking_router = sources.deposit_contract.lower(), sources.staking_router.lower()
    router_txs = set()
    events: dict[int, tuple[str, DepositRequest]] = {}
    for log in logs:
        address, tx = log['address'].lower(), _hex(log['transactionHash'])
        if address == staking_router:
            router_txs.add(tx)
        elif address == deposit_contract and log['topics'] and _hex(log['topics'][0]) == DEPOSIT_EVENT_TOPIC:
            data = log['data']
            event = _decode_deposit_event(
                bytes(data) if isinstance(data, (bytes, bytearray)) else bytes.fromhex(data[2:])
            )
            events[int(event.index)] = (tx, event)

    made_by_lido = []
    for deposit in deposits:
        found = events.get(int(deposit.index))
        if found is None or not _same(deposit, found[1]):
            raise DepositOriginUnknown(f'deposit [{deposit.index}] is not in the logs of EL block [{el_block_hash}]')
        if found[0] in router_txs:
            made_by_lido.append(deposit)
    return made_by_lido
