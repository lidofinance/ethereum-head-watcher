from dataclasses import dataclass
from secrets import token_bytes

import blst
import pytest

from src.handlers.deposit import DepositHandler, withdrawal_credentials_type
from src.keys_source.base_source import NamedKey
from src.providers.consensus.client import ConsensusClient
from src.providers.consensus.typings import (
    DepositRequest,
    PendingDeposit,
    Validator,
    ValidatorStatus,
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
    watcher.consensus.post_validators_by_ids.assert_called_once_with(block.message.state_root, [key.pubkey])
    watcher.consensus.get_pending_deposits.assert_not_called()


def test_front_run_seen_in_pending_queue(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    thief = key.deposit(foreign_wc, amount=1 * ETH)
    deposit = key.deposit(lido_wc, index=1)
    watcher.consensus.get_pending_deposits.return_value = [queued(thief), queued(deposit)]

    block = handle(watcher, [deposit])

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
    assert foreign_wc in alert.annotations.description
    watcher.consensus.get_pending_deposits.assert_called_once_with(block.message.state_root, {key.pubkey})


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


def test_two_valid_deposits_of_one_key_in_one_block(watcher: WatcherStub, key: Key, lido_wc: str):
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


def test_deposit_missing_from_the_queue_is_checked_as_its_last_entry(watcher: WatcherStub, key: Key, lido_wc: str):
    handle(watcher, [key.deposit(lido_wc)])
    assert not watcher.alertmanager.sent_alerts

    handle(watcher, [key.deposit(lido_wc, valid=False)])
    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(INVALID_SIGNATURE)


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
