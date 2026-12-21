"""
Which deposits of a block were made by Lido.

Anyone can deposit with Lido withdrawal credentials, and anyone can call the Lido deposit entry point
(`DepositSecurityModule.depositBufferedEther`, guarded by signatures only) from a contract and deposit in the same
transaction. So every deposit of a StakingRouter transaction is matched to the router event that made it
(lidofinance/core, `contracts/0.8.25/sr/StakingRouter.sol`):
- `deposit()` logs `StakingRouterETHDeposited(moduleId, amount)` and then makes `amount / 32 ETH` deposits of 32 ETH,
  with no foreign code called in between;
- `topUp()` makes its top-ups and then logs `StakingRouterETHTopUp(moduleId, amount)`, their sum.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from web3 import Web3

from src.providers.consensus.typings import DepositRequest

# keccak256('DepositEvent(bytes,bytes,bytes,bytes,bytes)')
DEPOSIT_EVENT_TOPIC = '0x649bbc62d0e31342afea4e5cd82d4049e7e1ee912fc0889aa790803be39038c5'
# keccak256('StakingRouterETHDeposited(uint256,uint256)')
ROUTER_DEPOSITED_TOPIC = '0x9151b7f88aca05d432bb395647ef52b2ffc454e3c6afb69c95345af6b5a778c0'
# keccak256('StakingRouterETHTopUp(uint256,uint256)')
ROUTER_TOP_UP_TOPIC = '0xa386429cbcaf32d5ed4d02c92d99aedf819a518331a57fdf150387259acf1973'
# keccak256('DepositableEthReceived(uint256)'): logged in between by `Lido.withdrawDepositableEther`
ROUTER_ETH_RECEIVED_TOPIC = '0x1a2089079e5f59e6c0028a2215f6ef1c1a75a9b52f79830ca47c3977a7853081'

GWEI = 10**9
DEPOSIT_32_ETH_GWEI = 32 * GWEI


class Origin(Enum):
    LIDO = 'lido'
    OTHER = 'other'
    # A StakingRouter transaction whose logs do not tell which deposit is the router's: checked as Lido's
    UNMATCHED = 'unmatched'
    # The logs were not read: checked as Lido's
    UNREAD = 'unread'
    # No execution layer to read the logs from: every deposit is checked
    NOT_CHECKED = 'not_checked'


@dataclass(frozen=True)
class DepositLogSources:
    deposit_contract: str
    staking_router: str


class DepositOriginUnknown(Exception):
    pass


@dataclass(frozen=True)
class _RouterLog:
    topic: str
    # Wei, from the data of the event; None when the data is not one word
    amount: Optional[int]


_TxLog = DepositRequest | _RouterLog


def _hex(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return '0x' + bytes(value).hex()
    return str(value).lower()


def _data(log: Any) -> bytes:
    data = log['data']
    return bytes(data) if isinstance(data, (bytes, bytearray)) else bytes.fromhex(data[2:])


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


def _router_batch(logs: list[_TxLog], position: int, step: int) -> list[DepositRequest]:
    """Deposits next to the router event at `position`, in the direction of `step`, up to another router event"""
    batch = []
    position += step
    while 0 <= position < len(logs):
        log = logs[position]
        if isinstance(log, DepositRequest):
            batch.append(log)
        elif log.topic != ROUTER_ETH_RECEIVED_TOPIC:
            break
        position += step
    return batch


def _claim(logs: list[_TxLog], position: int) -> Optional[list[DepositRequest]]:
    """The deposits the router event at `position` made, None when they can not be told"""
    event = logs[position]
    assert isinstance(event, _RouterLog)
    if event.amount is None:
        return None
    if event.topic == ROUTER_DEPOSITED_TOPIC:
        count, rest = divmod(event.amount, DEPOSIT_32_ETH_GWEI * GWEI)
        batch = _router_batch(logs, position, 1)[:count]
        if rest or len(batch) < count or any(int(d.amount) != DEPOSIT_32_ETH_GWEI for d in batch):
            return None
        return batch
    # Top-ups precede their event; every one is 1 ETH at least, so the sum tells how many there are
    target, rest = divmod(event.amount, GWEI)
    claimed, total = [], 0
    for deposit in _router_batch(logs, position, -1):
        if total >= target:
            break
        claimed.append(deposit)
        total += int(deposit.amount)
    return claimed if not rest and total == target else None


def _match_transaction(logs: list[_TxLog]) -> dict[int, Origin]:
    """Origin of every deposit of one transaction, by deposit index"""
    deposits = [int(log.index) for log in logs if isinstance(log, DepositRequest)]
    if all(isinstance(log, DepositRequest) for log in logs):
        return {index: Origin.OTHER for index in deposits}

    lido: set[int] = set()
    rest = Origin.OTHER
    for position, log in enumerate(logs):
        if isinstance(log, DepositRequest) or log.topic == ROUTER_ETH_RECEIVED_TOPIC:
            continue
        if log.topic not in (ROUTER_DEPOSITED_TOPIC, ROUTER_TOP_UP_TOPIC):
            # A router event this code does not know may stand for deposits too
            rest = Origin.UNMATCHED
            continue
        claimed = _claim(logs, position)
        if claimed is None or any(int(d.index) in lido for d in claimed):
            return {index: Origin.UNMATCHED for index in deposits}
        lido.update(int(d.index) for d in claimed)
    return {index: Origin.LIDO if index in lido else rest for index in deposits}


def deposit_origins(
    web3, sources: DepositLogSources, el_block_hash: Optional[str], deposits: list[DepositRequest]
) -> dict[str, Origin]:
    """
    Origin of each deposit, by deposit index. One `eth_getLogs` by block hash.

    Every deposit request comes from a deposit contract log of its EL block, so a deposit without one means the logs
    are of another block or incomplete: a node may answer an unknown block hash with an empty list.
    """
    if not el_block_hash:
        raise DepositOriginUnknown('the EL block of the deposits is unknown')

    # The beacon API spells addresses in lower case, web3 takes checksummed ones only
    addresses = [Web3.to_checksum_address(a) for a in (sources.deposit_contract, sources.staking_router)]
    logs = web3.eth.get_logs({'blockHash': el_block_hash, 'address': addresses})

    deposit_contract, staking_router = sources.deposit_contract.lower(), sources.staking_router.lower()
    transactions: dict[str, list[_TxLog]] = {}
    events: dict[int, tuple[str, DepositRequest]] = {}
    for log in sorted(logs, key=lambda log: int(log.get('logIndex', 0))):
        address, tx = log['address'].lower(), _hex(log['transactionHash'])
        topic = _hex(log['topics'][0]) if log['topics'] else ''
        if address == staking_router:
            data = _data(log)
            amount = int.from_bytes(data, 'big') if len(data) == 32 else None
            transactions.setdefault(tx, []).append(_RouterLog(topic, amount))
        elif address == deposit_contract and topic == DEPOSIT_EVENT_TOPIC:
            event = _decode_deposit_event(_data(log))
            events[int(event.index)] = (tx, event)
            transactions.setdefault(tx, []).append(event)

    origins = {}
    matched = {tx: _match_transaction(tx_logs) for tx, tx_logs in transactions.items()}
    for deposit in deposits:
        found = events.get(int(deposit.index))
        if found is None or not _same(deposit, found[1]):
            raise DepositOriginUnknown(f'deposit [{deposit.index}] is not in the logs of EL block [{el_block_hash}]')
        origins[deposit.index] = matched[found[0]][int(deposit.index)]
    return origins
