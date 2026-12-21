import threading
import time
from dataclasses import dataclass
from secrets import token_bytes
from types import SimpleNamespace
from unittest.mock import MagicMock

import blst
import pytest
from eth_abi import encode
from hexbytes import HexBytes
from web3 import Web3

from src.handlers import deposit as deposit_module
from src.handlers.deposit import (
    REGISTRY_TIMEOUT_SECONDS,
    DepositHandler,
    withdrawal_credentials_type,
)
from src.keys_source.base_source import NamedKey
from src.providers.consensus.client import ConsensusClient
from src.providers.consensus.typings import (
    DepositRequest,
    PendingDeposit,
    Validator,
    ValidatorStatus,
)
from src.utils.deposit_origin import (
    DEPOSIT_EVENT_TOPIC,
    ROUTER_DEPOSITED_TOPIC,
    ROUTER_ETH_RECEIVED_TOPIC,
    DepositLogSources,
)
from src.utils.deposit_signature import POP_DST, deposit_signing_root
from tests.execution_requests.helpers import (
    GLOAS_HEAD_SLOT,
    GLOAS_PARENT_SLOT,
    create_gloas_head_with_parent_requests,
    create_sample_block,
    create_validator,
    gen_random_address,
    gen_random_pubkey,
)
from tests.execution_requests.stubs import WatcherStub
from tests.node_fake import BeaconNodeFake

FRONT_RUN = 'HeadWatcherDepositFrontRun'
INVALID_SIGNATURE = 'HeadWatcherDepositInvalidSignature'
WRONG_TYPE = 'HeadWatcherDepositWrongWithdrawalCredentialsType'
CHECK_FAILED = 'HeadWatcherDepositCheckFailed'

ETH = 10**9
INVALID_SIGNATURE_HEX = '0x' + '00' * 96


@dataclass
class Key:
    sk: blst.SecretKey
    pubkey: str

    @staticmethod
    def random() -> 'Key':
        sk = blst.SecretKey()
        sk.keygen(token_bytes(32))
        return Key(sk=sk, pubkey='0x' + blst.P1(sk).compress().hex())

    def deposit(self, wc: str, amount: int = 32 * ETH, index: int = 0, valid: bool = True) -> DepositRequest:
        signature = INVALID_SIGNATURE_HEX
        if valid:
            root = deposit_signing_root(bytes.fromhex(self.pubkey[2:]), bytes.fromhex(wc[2:]), amount, bytes(4))
            signature = '0x' + blst.P2().hash_to(root, POP_DST).sign_with(self.sk).compress().hex()
        return DepositRequest(
            pubkey=self.pubkey, withdrawal_credentials=wc, amount=str(amount), signature=signature, index=str(index)
        )


def credentials(address: str, prefix: str = '0x01') -> str:
    return prefix + '00' * 11 + address[2:]


def queued(deposit: DepositRequest) -> PendingDeposit:
    return PendingDeposit(
        pubkey=deposit.pubkey,
        withdrawal_credentials=deposit.withdrawal_credentials,
        amount=deposit.amount,
        signature=deposit.signature,
        slot='30',
    )


def registered(key: Key, wc: str) -> Validator:
    validator = create_validator('100', key.pubkey, ValidatorStatus.PENDING_QUEUED)
    validator.validator.withdrawal_credentials = wc
    return validator


def alerts(watcher: WatcherStub, name: str):
    return [a for a in watcher.alertmanager.sent_alerts if a.labels.alertname.startswith(name)]


def handle(watcher: WatcherStub, deposits: list[DepositRequest]):
    block = create_sample_block(deposits=deposits)
    DepositHandler().handle(watcher, block).result()
    return block


@pytest.fixture
def key() -> Key:
    return Key.random()


@pytest.fixture
def lido_wc(withdrawal_address: str) -> str:
    return credentials(withdrawal_address)


@pytest.fixture
def foreign_wc() -> str:
    return credentials(gen_random_address())


def test_front_run_seen_in_registry(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    deposit = key.deposit(lido_wc)
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]

    block = handle(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert alert.labels.severity == 'critical'
    assert key.pubkey in alert.annotations.description
    assert lido_wc in alert.annotations.description
    assert foreign_wc in alert.annotations.description
    assert block.message.slot in alert.annotations.description
    watcher.consensus.post_validators_by_ids.assert_called_once()
    assert watcher.consensus.post_validators_by_ids.call_args.args == (block.message.state_root, [key.pubkey])
    watcher.consensus.get_pending_deposits.assert_not_called()


def test_front_run_seen_in_pending_queue(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    thief = key.deposit(foreign_wc, amount=1 * ETH)
    deposit = key.deposit(lido_wc, index=1)
    watcher.consensus.get_pending_deposits.return_value = [queued(thief), queued(deposit)]

    block = handle(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert foreign_wc in alert.annotations.description
    watcher.consensus.get_pending_deposits.assert_called_once()
    assert watcher.consensus.get_pending_deposits.call_args.args == (block.message.state_root, {key.pubkey})


def test_invalid_signature_without_earlier_valid_deposit(watcher: WatcherStub, key: Key, lido_wc: str):
    deposit = key.deposit(lido_wc, valid=False)
    watcher.consensus.get_pending_deposits.return_value = [queued(deposit)]

    handle(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(INVALID_SIGNATURE)
    assert alert.labels.severity == 'critical'
    assert key.pubkey in alert.annotations.description


def test_invalid_signature_is_not_saved_by_a_later_valid_deposit(watcher: WatcherStub, key: Key, lido_wc: str):
    """Two deposits of one key in one block: the first is dropped by the CL, the second creates the validator"""
    invalid = key.deposit(lido_wc, amount=1 * ETH, index=7, valid=False)
    valid = key.deposit(lido_wc, amount=31 * ETH, index=8)
    watcher.consensus.get_pending_deposits.return_value = [queued(invalid), queued(valid)]

    handle(watcher, [valid, invalid])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(INVALID_SIGNATURE)
    assert 'Deposit index: 7' in alert.annotations.description
    assert 'Deposit index: 8' not in alert.annotations.description


def test_invalid_top_up_after_a_valid_first_deposit_in_one_block(watcher: WatcherStub, key: Key, lido_wc: str):
    first = key.deposit(lido_wc, amount=1 * ETH, index=3)
    second = key.deposit(lido_wc, amount=31 * ETH, index=4, valid=False)
    watcher.consensus.get_pending_deposits.return_value = [queued(first), queued(second)]

    handle(watcher, [first, second])

    assert not watcher.alertmanager.sent_alerts


def test_wrong_credentials_type_seen_in_registry(watcher: WatcherStub, key: Key, withdrawal_address: str):
    deposit = key.deposit(credentials(withdrawal_address, '0x01'))
    validator_wc = credentials(withdrawal_address, '0x02')
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, validator_wc)]

    handle(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(WRONG_TYPE)
    assert alert.labels.severity == 'high'
    assert validator_wc in alert.annotations.description


def test_wrong_credentials_type_seen_in_pending_queue(watcher: WatcherStub, key: Key, withdrawal_address: str):
    earlier = key.deposit(credentials(withdrawal_address, '0x01'), amount=1 * ETH)
    deposit = key.deposit(credentials(withdrawal_address, '0x02'), amount=2047 * ETH, index=1)
    watcher.consensus.get_pending_deposits.return_value = [queued(earlier), queued(deposit)]

    handle(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(WRONG_TYPE)


def test_first_deposit(watcher: WatcherStub, key: Key, lido_wc: str):
    deposit = key.deposit(lido_wc)
    watcher.consensus.get_pending_deposits.return_value = [queued(deposit)]

    handle(watcher, [deposit])

    assert not watcher.alertmanager.sent_alerts


def test_top_up(watcher: WatcherStub, key: Key, withdrawal_address: str):
    wc = credentials(withdrawal_address, '0x02')
    # A top-up needs no valid signature: the key already has a validator
    deposit = key.deposit(wc, amount=100 * ETH, valid=False)
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, wc)]

    handle(watcher, [deposit])

    assert not watcher.alertmanager.sent_alerts
    watcher.consensus.get_pending_deposits.assert_not_called()


def test_second_deposit_while_the_first_is_queued(watcher: WatcherStub, key: Key, lido_wc: str):
    first = key.deposit(lido_wc, amount=1 * ETH)
    second = key.deposit(lido_wc, amount=31 * ETH, index=1)
    other = Key.random().deposit(lido_wc, index=2)
    watcher.consensus.get_pending_deposits.return_value = [queued(first), queued(other), queued(second)]

    handle(watcher, [second])

    assert not watcher.alertmanager.sent_alerts


def test_invalid_foreign_deposit_before_ours_is_skipped(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    junk = key.deposit(foreign_wc, amount=1 * ETH, valid=False)
    deposit = key.deposit(lido_wc, index=1)
    watcher.consensus.get_pending_deposits.return_value = [queued(junk), queued(deposit)]

    handle(watcher, [deposit])

    assert not watcher.alertmanager.sent_alerts


@pytest.mark.parametrize('prefix', ['0x00', '0x01', '0x02'])
def test_deposit_to_foreign_credentials_is_ignored(watcher: WatcherStub, withdrawal_address: str, key: Key, prefix):
    handle(watcher, [key.deposit(credentials(gen_random_address(), prefix), valid=False)])

    assert not watcher.alertmanager.sent_alerts
    watcher.consensus.post_validators_by_ids.assert_not_called()


def test_queue_is_read_once_for_all_new_keys(watcher: WatcherStub, lido_wc: str, foreign_wc: str):
    keys = [Key.random() for _ in range(3)]
    ours = [k.deposit(lido_wc, index=i + 1) for i, k in enumerate(keys)]
    thief = keys[1].deposit(foreign_wc, amount=1 * ETH)
    watcher.consensus.get_pending_deposits.return_value = [
        queued(ours[0]),
        queued(thief),
        queued(ours[1]),
        queued(ours[2]),
    ]

    handle(watcher, ours)

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert keys[1].pubkey in alert.annotations.description
    assert keys[0].pubkey not in alert.annotations.description
    watcher.consensus.get_pending_deposits.assert_called_once()
    assert watcher.consensus.get_pending_deposits.call_args.args[1] == {k.pubkey for k in keys}


def test_deposit_missing_from_the_queue_fails_the_check(watcher: WatcherStub, key: Key, lido_wc: str):
    deposit = key.deposit(lido_wc, index=5)
    watcher.consensus.get_pending_deposits.return_value = [queued(key.deposit(lido_wc, amount=1 * ETH))]

    handle(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(CHECK_FAILED)
    assert 'deposit [5] is not in the pending deposits queue' in alert.annotations.description
    assert key.pubkey in alert.annotations.description


def test_operator_of_a_known_key_is_named(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    watcher.user_keys[key.pubkey] = NamedKey(
        key=key.pubkey, operatorName='Test operator 1', operatorIndex='5', moduleIndex='3'
    )
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]

    handle(watcher, [key.deposit(lido_wc)])

    [alert] = watcher.alertmanager.sent_alerts
    assert 'Module: 3, operator: Test operator 1 (5)' in alert.annotations.description


def test_gloas_parent_requests(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]
    head = create_gloas_head_with_parent_requests(watcher, deposits=[key.deposit(lido_wc)])

    DepositHandler().handle(watcher, head).result()

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert f'Slot: [{GLOAS_PARENT_SLOT}]' in alert.annotations.description
    assert f'(applied at [{GLOAS_HEAD_SLOT}]' in alert.annotations.description
    # Read from the state the head leaves behind, the only one the deposit is applied to
    assert watcher.consensus.post_validators_by_ids.call_args.args[0] == head.message.state_root


def test_a_batch_of_keys_is_read_with_one_post(watcher: WatcherStub, lido_wc: str):
    """Deposit batches of over a hundred keys happen; their pubkeys do not fit into the query of a GET"""
    pubkeys = [gen_random_pubkey() for _ in range(150)]
    node = BeaconNodeFake(validators={str(i): pubkey for i, pubkey in enumerate(pubkeys)}).start()
    node.withdrawal_credentials = {pubkey: lido_wc for pubkey in pubkeys[1:]}
    watcher.consensus = ConsensusClient([node.url])
    deposits = [
        DepositRequest(
            pubkey=pubkey,
            withdrawal_credentials=lido_wc,
            amount=str(ETH),
            signature=INVALID_SIGNATURE_HEX,
            index=str(i),
        )
        for i, pubkey in enumerate(pubkeys)
    ]
    try:
        handle(watcher, deposits)
    finally:
        node.stop()

    assert node.requests['POST states/{state}/validators'] == 1
    assert node.requests['states/{state}/validators'] == 0
    assert node.validator_id_batches == [pubkeys]
    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert pubkeys[0] in alert.annotations.description
    assert pubkeys[1] not in alert.annotations.description


def test_nothing_is_checked_without_withdrawal_addresses(key: Key, foreign_wc: str):
    watcher = WatcherStub()

    handle(watcher, [key.deposit(foreign_wc)])

    assert not watcher.alertmanager.sent_alerts
    watcher.consensus.post_validators_by_ids.assert_not_called()


@pytest.mark.parametrize(
    'wc, expected',
    [
        ('0x01' + '00' * 11 + 'ab' * 20, '0x01'),
        ('0x02' + '00' * 11 + 'AB' * 20, '0x02'),
        ('0x00' + '00' * 11 + 'ab' * 20, None),
        ('0x03' + '00' * 11 + 'ab' * 20, None),
        ('0x01' + '00' * 10 + '01' + 'ab' * 20, None),
        ('0x01' + '00' * 11 + 'cd' * 20, None),
        ('0x01' + '00' * 11 + 'ab' * 19, None),
    ],
)
def test_withdrawal_credentials_type(wc, expected):
    assert withdrawal_credentials_type(wc, {'0x' + 'ab' * 20}) == expected


def test_registry_alert_is_sent_when_the_queue_read_fails(watcher: WatcherStub, lido_wc: str, foreign_wc: str):
    """A registered key is front-run, the queue read for a new key fails: the first alert goes out all the same"""
    stolen, new = Key.random(), Key.random()
    watcher.consensus.post_validators_by_ids.return_value = [registered(stolen, foreign_wc)]
    watcher.consensus.get_pending_deposits.side_effect = TimeoutError('read timed out')

    handle(watcher, [stolen.deposit(lido_wc, index=1), new.deposit(lido_wc, index=2)])

    [front_run] = alerts(watcher, FRONT_RUN)
    assert stolen.pubkey in front_run.annotations.description
    [failed] = alerts(watcher, CHECK_FAILED)
    assert failed.labels.severity == 'high'
    assert 'pending deposits queue was not read (TimeoutError)' in failed.annotations.description
    assert new.pubkey in failed.annotations.description
    assert stolen.pubkey not in failed.annotations.description


def test_failed_registry_read_is_reported(watcher: WatcherStub, key: Key, lido_wc: str):
    watcher.consensus.post_validators_by_ids.side_effect = ConnectionError(
        'Max retries exceeded with url: /v2/secret-key/eth/v1/beacon/states'
    )

    handle(watcher, [key.deposit(lido_wc, index=4)])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(CHECK_FAILED)
    assert 'validator registry was not read (ConnectionError)' in alert.annotations.description
    assert 'secret-key' not in alert.annotations.description
    assert 'deposit index: 4' in alert.annotations.description
    watcher.consensus.get_pending_deposits.assert_not_called()


def test_node_ignoring_the_ids_filter_fails_the_check(watcher: WatcherStub, key: Key, lido_wc: str):
    watcher.consensus.post_validators_by_ids.return_value = [
        registered(key, lido_wc),
        registered(Key.random(), lido_wc),
    ]

    handle(watcher, [key.deposit(lido_wc)])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(CHECK_FAILED)


def test_registry_is_read_with_a_short_timeout(watcher: WatcherStub, key: Key, lido_wc: str):
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, lido_wc)]

    handle(watcher, [key.deposit(lido_wc)])

    kwargs = watcher.consensus.post_validators_by_ids.call_args.kwargs
    assert 0 < kwargs['timeout'] <= REGISTRY_TIMEOUT_SECONDS <= 5
    assert kwargs['retry_strategy'].total == 1


def test_registered_and_queued_keys_in_one_block(watcher: WatcherStub, lido_wc: str, foreign_wc: str):
    stolen, burnt, fine = Key.random(), Key.random(), Key.random()
    burnt_deposit = burnt.deposit(lido_wc, index=2, valid=False)
    fine_deposit = fine.deposit(lido_wc, index=3)
    watcher.consensus.post_validators_by_ids.return_value = [registered(stolen, foreign_wc)]
    watcher.consensus.get_pending_deposits.return_value = [queued(burnt_deposit), queued(fine_deposit)]

    handle(watcher, [stolen.deposit(lido_wc, index=1), burnt_deposit, fine_deposit])

    [front_run] = alerts(watcher, FRONT_RUN)
    assert stolen.pubkey in front_run.annotations.description
    [invalid] = alerts(watcher, INVALID_SIGNATURE)
    assert burnt.pubkey in invalid.annotations.description
    assert len(watcher.alertmanager.sent_alerts) == 2
    assert watcher.consensus.get_pending_deposits.call_args.args[1] == {burnt.pubkey, fine.pubkey}


def test_head_deposit_is_matched_to_its_own_entry_not_an_older_twin(watcher: WatcherStub, key: Key, lido_wc: str):
    """An older entry with the same credentials, amount and signature is not the deposit of this head"""
    twin = key.deposit(lido_wc, amount=1 * ETH, valid=False)
    first_valid = key.deposit(lido_wc, amount=31 * ETH, index=1)
    deposit = key.deposit(lido_wc, amount=1 * ETH, index=2, valid=False)
    watcher.consensus.get_pending_deposits.return_value = [queued(twin), queued(first_valid), queued(deposit)]

    handle(watcher, [deposit])

    assert not alerts(watcher, INVALID_SIGNATURE)


def test_twin_deposits_of_one_head_take_one_entry_each(watcher: WatcherStub, key: Key, lido_wc: str):
    first = key.deposit(lido_wc, amount=1 * ETH, index=1, valid=False)
    valid = key.deposit(lido_wc, amount=31 * ETH, index=2)
    twin = key.deposit(lido_wc, amount=1 * ETH, index=3, valid=False)
    watcher.consensus.get_pending_deposits.return_value = [queued(first), queued(valid), queued(twin)]

    handle(watcher, [first, valid, twin])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(INVALID_SIGNATURE)
    assert 'Deposit index: 1' in alert.annotations.description
    assert 'Deposit index: 3' not in alert.annotations.description


class AddressesCounted(WatcherStub):
    def __init__(self, addresses_error: Exception | None = None):
        super().__init__()
        self.addresses_read = 0
        self.addresses_error = addresses_error

    @property  # type: ignore[override]
    def valid_withdrawal_addresses(self):
        self.addresses_read += 1
        if self.addresses_error:
            raise self.addresses_error
        return {'0x' + 'ab' * 20}

    @valid_withdrawal_addresses.setter
    def valid_withdrawal_addresses(self, _):
        pass


def test_block_without_deposits_does_not_read_the_addresses():
    watcher = AddressesCounted(addresses_error=RuntimeError('execution layer is down'))

    DepositHandler().handle(watcher, create_sample_block()).result()

    assert watcher.addresses_read == 0


def test_unreadable_addresses_are_reported_once_until_they_are_read(key: Key):
    watcher = AddressesCounted(addresses_error=RuntimeError('execution layer is down'))
    handler = DepositHandler()
    first, second, third, fourth = (key.deposit(credentials('0x' + 'ab' * 20), index=i) for i in range(4))

    handler.handle(watcher, create_sample_block(deposits=[first])).result()
    handler.handle(watcher, create_sample_block(deposits=[second])).result()

    [alert] = alerts(watcher, CHECK_FAILED)
    assert len(watcher.alertmanager.sent_alerts) == 1
    assert 'withdrawal addresses were not read' in alert.annotations.description
    assert 'deposit index: 0' in alert.annotations.description
    watcher.consensus.post_validators_by_ids.assert_not_called()

    watcher.addresses_error = None
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, credentials(gen_random_address()))]
    handler.handle(watcher, create_sample_block(deposits=[third])).result()

    assert len(alerts(watcher, FRONT_RUN)) == 1

    watcher.addresses_error = RuntimeError('execution layer is down again')
    handler.handle(watcher, create_sample_block(deposits=[fourth])).result()

    assert len(alerts(watcher, CHECK_FAILED)) == 2


DEPOSIT_CONTRACT = '0x00000000219ab540356cBB839Cbe05303d7705Fa'
STAKING_ROUTER = '0xFdDf38947aFB03C621C71b06C9C70bce73f12999'
EL_BLOCK_HASH = '0x' + 'ee' * 32
LIDO_TX = '0x' + '11' * 32
OTHER_TX = '0x' + '22' * 32


def deposit_log(deposit: DepositRequest, tx: str, amount: int | None = None) -> dict:
    data = encode(
        ['bytes'] * 5,
        [
            bytes.fromhex(deposit.pubkey[2:]),
            bytes.fromhex(deposit.withdrawal_credentials[2:]),
            int(deposit.amount if amount is None else amount).to_bytes(8, 'little'),
            bytes.fromhex(deposit.signature[2:]),
            int(deposit.index).to_bytes(8, 'little'),
        ],
    )
    return {
        'address': DEPOSIT_CONTRACT,
        'topics': [HexBytes(DEPOSIT_EVENT_TOPIC)],
        'data': HexBytes(data),
        'transactionHash': HexBytes(tx),
    }


def router_log(tx: str, keys: int = 1, topic: str = ROUTER_DEPOSITED_TOPIC, amount: int | None = None) -> dict:
    """`StakingRouterETHDeposited` for `keys` deposits of 32 ETH by default; `amount` in wei"""
    return {
        'address': STAKING_ROUTER,
        'topics': [HexBytes(topic), HexBytes(encode(['uint256'], [1]))],
        'data': HexBytes(encode(['uint256'], [keys * 32 * ETH * 10**9 if amount is None else amount])),
        'transactionHash': HexBytes(tx),
    }


@pytest.fixture
def get_logs(watcher: WatcherStub, monkeypatch) -> MagicMock:
    monkeypatch.setattr('src.handlers.deposit.time.sleep', lambda _: None)
    watcher.execution = SimpleNamespace(eth=SimpleNamespace(get_logs=MagicMock(return_value=[])))
    watcher.deposit_log_sources = DepositLogSources(deposit_contract=DEPOSIT_CONTRACT, staking_router=STAKING_ROUTER)
    return watcher.execution.eth.get_logs


def handle_at(watcher: WatcherStub, deposits: list[DepositRequest]):
    block = create_sample_block(deposits=deposits)
    block.message.body.execution_payload.block_hash = EL_BLOCK_HASH
    DepositHandler().handle(watcher, block).result()


def test_deposit_made_by_lido_is_checked(
    watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str, foreign_wc: str
):
    deposit = key.deposit(lido_wc, index=9)
    get_logs.return_value = [router_log(LIDO_TX), deposit_log(deposit, LIDO_TX)]
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]

    handle_at(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert 'Made by Lido: yes' in alert.annotations.description
    get_logs.assert_called_once_with({'blockHash': EL_BLOCK_HASH, 'address': [DEPOSIT_CONTRACT, STAKING_ROUTER]})


def test_addresses_of_the_beacon_api_are_checksummed(watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str):
    watcher.deposit_log_sources = DepositLogSources(DEPOSIT_CONTRACT.lower(), STAKING_ROUTER.lower())

    handle_at(watcher, [key.deposit(lido_wc)])

    assert get_logs.call_args.args[0]['address'] == [DEPOSIT_CONTRACT, STAKING_ROUTER]


def test_deposit_not_made_by_lido_is_not_checked(
    watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str, foreign_wc: str
):
    """1 ETH with our credentials to a key that already has a validator of its own: no alert for the price of gas"""
    deposit = key.deposit(lido_wc, amount=1 * ETH, valid=False)
    get_logs.return_value = [router_log(LIDO_TX), deposit_log(deposit, OTHER_TX)]
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]

    handle_at(watcher, [deposit])

    assert not watcher.alertmanager.sent_alerts
    watcher.consensus.post_validators_by_ids.assert_not_called()
    watcher.consensus.get_pending_deposits.assert_not_called()


def test_only_deposits_made_by_lido_are_checked(
    watcher: WatcherStub, get_logs: MagicMock, lido_wc: str, foreign_wc: str
):
    ours, theirs = Key.random(), Key.random()
    our_deposit, their_deposit = ours.deposit(lido_wc, index=1), theirs.deposit(lido_wc, index=2)
    get_logs.return_value = [
        deposit_log(their_deposit, OTHER_TX),
        router_log(LIDO_TX),
        deposit_log(our_deposit, LIDO_TX),
    ]
    watcher.consensus.post_validators_by_ids.return_value = [registered(ours, foreign_wc)]

    handle_at(watcher, [our_deposit, their_deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert ours.pubkey in alert.annotations.description
    assert watcher.consensus.post_validators_by_ids.call_args.args[1] == [ours.pubkey]


@pytest.mark.parametrize('logs', ['none', 'other amount', 'error'])
def test_unknown_origin_is_reported_and_checked_as_ours(
    watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str, foreign_wc: str, logs: str
):
    """A node may answer a block hash it does not know yet with an empty list"""
    deposit = key.deposit(lido_wc, index=6)
    if logs == 'other amount':
        get_logs.return_value = [router_log(LIDO_TX), deposit_log(deposit, LIDO_TX, amount=1 * ETH)]
    elif logs == 'error':
        get_logs.side_effect = ValueError('header not found')
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]

    handle_at(watcher, [deposit])

    [front_run] = alerts(watcher, FRONT_RUN)
    assert 'Made by Lido: unknown' in front_run.annotations.description
    [failed] = alerts(watcher, CHECK_FAILED)
    assert 'deposit transactions were not read' in failed.annotations.description
    assert key.pubkey in failed.annotations.description
    assert get_logs.call_count == 2


def test_logs_are_read_again_when_the_node_does_not_have_the_block_yet(
    watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str
):
    deposit = key.deposit(lido_wc)
    get_logs.side_effect = [ValueError('block not found'), [router_log(LIDO_TX), deposit_log(deposit, LIDO_TX)]]
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, lido_wc)]

    handle_at(watcher, [deposit])

    assert not watcher.alertmanager.sent_alerts
    assert get_logs.call_count == 2


def test_without_execution_layer_every_deposit_is_checked(
    watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str
):
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]

    handle(watcher, [key.deposit(lido_wc)])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert 'Made by Lido: not checked, no execution layer' in alert.annotations.description


def test_gloas_logs_are_read_from_the_parent_payload(watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str):
    deposit = key.deposit(lido_wc)
    head = create_gloas_head_with_parent_requests(watcher, deposits=[deposit])
    parent_payload = head.message.body.signed_execution_payload_bid.message.parent_block_hash
    get_logs.return_value = [router_log(LIDO_TX), deposit_log(deposit, LIDO_TX)]
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, lido_wc)]

    DepositHandler().handle(watcher, head).result()

    assert get_logs.call_args.args[0]['blockHash'] == parent_payload
    assert not watcher.alertmanager.sent_alerts


def test_deposit_event_topic():
    assert '0x' + Web3.keccak(text='DepositEvent(bytes,bytes,bytes,bytes,bytes)').hex().removeprefix('0x') == (
        DEPOSIT_EVENT_TOPIC
    )


def eth_received_log(tx: str) -> dict:
    return {
        'address': STAKING_ROUTER,
        'topics': [HexBytes(ROUTER_ETH_RECEIVED_TOPIC)],
        'data': HexBytes(encode(['uint256'], [32 * ETH * 10**9])),
        'transactionHash': HexBytes(tx),
    }


def test_wrapper_around_the_router_gets_no_alert(
    watcher: WatcherStub, get_logs: MagicMock, lido_wc: str, foreign_wc: str
):
    ours, thief = Key.random(), Key.random()
    our_deposit, their_deposit = ours.deposit(lido_wc, index=1), thief.deposit(lido_wc, amount=1 * ETH, index=2)
    get_logs.return_value = [
        router_log(LIDO_TX),
        eth_received_log(LIDO_TX),
        deposit_log(our_deposit, LIDO_TX),
        deposit_log(their_deposit, LIDO_TX),
    ]
    validators = {ours.pubkey: registered(ours, lido_wc), thief.pubkey: registered(thief, foreign_wc)}
    watcher.consensus.post_validators_by_ids.side_effect = lambda _, ids, **__: [validators[i] for i in ids]

    handle_at(watcher, [our_deposit, their_deposit])

    assert not watcher.alertmanager.sent_alerts
    assert watcher.consensus.post_validators_by_ids.call_args.args[1] == [ours.pubkey]


def test_unmatched_router_transaction_is_checked_as_lido_and_says_so(
    watcher: WatcherStub, get_logs: MagicMock, lido_wc: str, foreign_wc: str
):
    ours, thief = Key.random(), Key.random()
    our_deposit, their_deposit = ours.deposit(lido_wc, index=1), thief.deposit(lido_wc, amount=1 * ETH, index=2)
    get_logs.return_value = [
        router_log(LIDO_TX, keys=2),
        deposit_log(our_deposit, LIDO_TX),
        deposit_log(their_deposit, LIDO_TX),
    ]
    watcher.consensus.post_validators_by_ids.return_value = [registered(ours, lido_wc), registered(thief, foreign_wc)]

    handle_at(watcher, [our_deposit, their_deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert thief.pubkey in alert.annotations.description
    assert 'Made by Lido: unknown, the StakingRouter logs of its transaction do not account for it' in (
        alert.annotations.description
    )


@pytest.mark.parametrize('their_wc', ['ours', 'foreign'])
def test_foreign_twin_later_in_the_head_does_not_hide_a_burnt_lido_deposit(
    watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str, foreign_wc: str, their_wc: str
):
    """The queue holds every deposit of the key, so the Lido one is located among all of them, not from the end"""
    burnt = key.deposit(lido_wc, index=1, valid=False)
    valid = key.deposit(lido_wc if their_wc == 'ours' else foreign_wc, amount=1 * ETH, index=2)
    twin = DepositRequest(
        pubkey=burnt.pubkey,
        withdrawal_credentials=burnt.withdrawal_credentials,
        amount=burnt.amount,
        signature=burnt.signature,
        index='3',
    )
    get_logs.return_value = [
        router_log(LIDO_TX),
        deposit_log(burnt, LIDO_TX),
        deposit_log(valid, OTHER_TX),
        deposit_log(twin, OTHER_TX),
    ]
    watcher.consensus.get_pending_deposits.return_value = [queued(burnt), queued(valid), queued(twin)]

    handle_at(watcher, [burnt, valid, twin])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(INVALID_SIGNATURE)
    assert 'Deposit index: 1' in alert.annotations.description
    assert 'Made by Lido: yes' in alert.annotations.description


def test_foreign_valid_deposit_earlier_in_the_head_front_runs_ours(
    watcher: WatcherStub, get_logs: MagicMock, key: Key, lido_wc: str, foreign_wc: str
):
    thief = key.deposit(foreign_wc, amount=1 * ETH, index=1)
    ours = key.deposit(lido_wc, index=2)
    get_logs.return_value = [deposit_log(thief, OTHER_TX), router_log(LIDO_TX), deposit_log(ours, LIDO_TX)]
    watcher.consensus.get_pending_deposits.return_value = [queued(thief), queued(ours)]

    handle_at(watcher, [thief, ours])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert foreign_wc in alert.annotations.description


def test_registry_post_is_retried_once(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    node = BeaconNodeFake(validators={'0': key.pubkey}).start()
    node.withdrawal_credentials = {key.pubkey: foreign_wc}
    node.post_validators_statuses = [503]
    watcher.consensus = ConsensusClient([node.url])
    try:
        handle(watcher, [key.deposit(lido_wc)])
    finally:
        node.stop()

    assert node.requests['POST states/{state}/validators'] == 2
    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)


def test_error_while_replaying_one_key_fails_that_key_only(
    watcher: WatcherStub, monkeypatch, lido_wc: str, foreign_wc: str
):
    stolen, broken, queued_stolen = Key.random(), Key.random(), Key.random()
    deposits = [
        stolen.deposit(lido_wc, index=1),
        broken.deposit(lido_wc, index=2),
        queued_stolen.deposit(lido_wc, index=3),
    ]
    thief = queued_stolen.deposit(foreign_wc, amount=1 * ETH)
    watcher.consensus.post_validators_by_ids.return_value = [registered(stolen, foreign_wc)]
    watcher.consensus.get_pending_deposits.return_value = [queued(thief), queued(deposits[1]), queued(deposits[2])]
    check = deposit_module.is_valid_deposit_signature_hex

    def blst_missing_for_one_key(pubkey, *args):
        if pubkey == broken.pubkey:
            raise ImportError('No module named blst')
        return check(pubkey, *args)

    monkeypatch.setattr(deposit_module, 'is_valid_deposit_signature_hex', blst_missing_for_one_key)

    handle(watcher, deposits)

    [front_run] = alerts(watcher, FRONT_RUN)
    assert stolen.pubkey in front_run.annotations.description
    assert queued_stolen.pubkey in front_run.annotations.description
    [failed] = alerts(watcher, CHECK_FAILED)
    assert 'pending deposits queue was not replayed (ImportError)' in failed.annotations.description
    assert broken.pubkey in failed.annotations.description
    assert stolen.pubkey not in failed.annotations.description


def test_unexpected_error_fails_the_check_of_what_is_left(watcher: WatcherStub, lido_wc: str, foreign_wc: str):
    stolen, garbled, new = Key.random(), Key.random(), Key.random()
    deposits = [stolen.deposit(lido_wc, index=1), garbled.deposit(lido_wc, index=2), new.deposit(lido_wc, index=3)]
    garbled_validator = registered(garbled, lido_wc)
    garbled_validator.validator.withdrawal_credentials = None
    watcher.consensus.post_validators_by_ids.return_value = [registered(stolen, foreign_wc), garbled_validator]

    handle(watcher, deposits)

    [front_run] = alerts(watcher, FRONT_RUN)
    assert stolen.pubkey in front_run.annotations.description
    [failed] = alerts(watcher, CHECK_FAILED)
    assert 'deposits were not checked (AttributeError)' in failed.annotations.description
    assert garbled.pubkey in failed.annotations.description
    assert new.pubkey in failed.annotations.description
    assert stolen.pubkey not in failed.annotations.description


def test_failed_alert_delivery_leaves_the_head_unhandled(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    """The head is retried and the alerts already sent are not repeated"""
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]
    watcher.alertmanager.send_alerts = MagicMock(side_effect=ConnectionError('alertmanager is down'))

    with pytest.raises(ConnectionError):
        handle(watcher, [key.deposit(lido_wc)])


@pytest.fixture
def short_budget(monkeypatch):
    monkeypatch.setattr(deposit_module, 'HEAD_BUDGET_SECONDS', 1.0)
    monkeypatch.setattr(deposit_module, 'MIN_READ_SECONDS', 0.5)
    released = threading.Event()
    yield released
    released.set()


def test_hanging_read_fails_the_check_by_the_deadline(
    watcher: WatcherStub, short_budget: threading.Event, key: Key, lido_wc: str
):
    watcher.consensus.post_validators_by_ids.side_effect = lambda *_, **__: short_budget.wait(5)

    started = time.monotonic()
    handle(watcher, [key.deposit(lido_wc, index=4)])

    assert time.monotonic() - started < 2
    # Both attempts of the registry read fit into what is left
    assert watcher.consensus.post_validators_by_ids.call_args.kwargs['timeout'] <= 1.0 / 2
    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(CHECK_FAILED)
    assert 'validator registry was not read (no answer within the 1.0 s budget of the head)' in (
        alert.annotations.description
    )
    assert 'deposit index: 4' in alert.annotations.description


def test_stage_without_time_left_is_not_started(
    watcher: WatcherStub, short_budget: threading.Event, key: Key, lido_wc: str
):
    def slow_registry(*_, **__):
        threading.Event().wait(0.6)
        return []

    watcher.consensus.post_validators_by_ids.side_effect = slow_registry

    handle(watcher, [key.deposit(lido_wc)])

    watcher.consensus.get_pending_deposits.assert_not_called()
    [alert] = watcher.alertmanager.sent_alerts
    assert 'pending deposits queue was not read (no time left of the 1.0 s budget of the head)' in (
        alert.annotations.description
    )


def test_reads_get_what_is_left_of_the_budget(watcher: WatcherStub, key: Key, lido_wc: str):
    deposit = key.deposit(lido_wc)
    watcher.consensus.get_pending_deposits.return_value = [queued(deposit)]

    handle(watcher, [deposit])

    assert 0 < watcher.consensus.get_pending_deposits.call_args.kwargs['budget_seconds'] <= 8
    assert 0 < watcher.consensus.post_validators_by_ids.call_args.kwargs['timeout'] <= 8 / 2


def test_slow_failure_of_the_logs_read_is_not_retried(
    watcher: WatcherStub, get_logs: MagicMock, monkeypatch, key: Key, lido_wc: str
):
    """The retry is for a node that does not have the block yet and says so at once, not for one that hangs"""
    monkeypatch.setattr(deposit_module, 'ORIGIN_FAST_FAILURE_SECONDS', 0.05)

    def slow_failure(*_):
        threading.Event().wait(0.1)
        raise ValueError('read timed out')

    get_logs.side_effect = slow_failure

    handle_at(watcher, [key.deposit(lido_wc)])

    assert get_logs.call_count == 1
    [failed] = alerts(watcher, CHECK_FAILED)
    assert "deposit transactions were not read, checked as Lido's (ValueError)" in failed.annotations.description
