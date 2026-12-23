import threading
import time
from dataclasses import asdict, dataclass
from secrets import token_bytes
from unittest.mock import MagicMock

import blst
import pytest

from src import variables
from src.handlers import deposit as deposit_module
from src.handlers.deposit import (
    HEAD_BUDGET_SECONDS,
    MIN_READ_SECONDS,
    QUEUE_TIMEOUT_SECONDS,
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


@pytest.fixture(autouse=True)
def withdrawal_address(monkeypatch) -> str:
    address = gen_random_address()
    monkeypatch.setattr(variables, 'VALID_WITHDRAWAL_ADDRESSES', [address.lower()])
    return address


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


def test_foreign_deposits_of_the_key_at_the_head_take_their_places_in_the_queue(
    watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str
):
    """The deposit with other credentials is not checked, but it is what the later one of ours is a top-up of"""
    burnt = key.deposit(lido_wc, index=1, valid=False)
    thief = key.deposit(foreign_wc, amount=1 * ETH, index=2)
    late = key.deposit(lido_wc, index=3, valid=False)
    watcher.consensus.get_pending_deposits.return_value = [queued(burnt), queued(thief), queued(late)]

    handle(watcher, [burnt, thief, late])

    [invalid] = alerts(watcher, INVALID_SIGNATURE)
    assert 'Deposit index: 1' in invalid.annotations.description
    [front_run] = alerts(watcher, FRONT_RUN)
    assert 'Deposit index: 3' in front_run.annotations.description
    assert len(watcher.alertmanager.sent_alerts) == 2


def test_execution_layer_is_not_needed(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    watcher.execution = MagicMock()
    watcher.consensus.post_validators_by_ids.return_value = [registered(key, foreign_wc)]

    handle(watcher, [key.deposit(lido_wc)])

    assert len(alerts(watcher, FRONT_RUN)) == 1
    assert not watcher.execution.mock_calls


@pytest.mark.parametrize(
    'addresses, error',
    [
        ([], 'needs VALID_WITHDRAWAL_ADDRESSES'),
        (['0x' + 'ab' * 19], 'Malformed addresses'),
        (['0x' + 'ab' * 20, ' 0x' + 'cd' * 20], 'Malformed addresses'),
    ],
)
def test_handler_does_not_start_without_valid_withdrawal_addresses(monkeypatch, addresses, error):
    monkeypatch.setattr(variables, 'VALID_WITHDRAWAL_ADDRESSES', addresses)

    with pytest.raises(ValueError, match=error):
        DepositHandler()


def test_withdrawal_addresses_are_logged_at_startup(caplog, withdrawal_address: str):
    with caplog.at_level('INFO'):
        DepositHandler()

    assert withdrawal_address.lower() in caplog.text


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


def test_two_attempts_of_both_reads_fit_the_budget():
    assert 2 * (REGISTRY_TIMEOUT_SECONDS + QUEUE_TIMEOUT_SECONDS) + MIN_READ_SECONDS <= HEAD_BUDGET_SECONDS


@pytest.mark.parametrize('hosts, retries', [(['a'], 1), (['a', 'b'], 0)])
def test_second_attempt_is_made_only_without_another_node(watcher: WatcherStub, key: Key, lido_wc: str, hosts, retries):
    deposit = key.deposit(lido_wc)
    watcher.consensus.hosts = hosts
    watcher.consensus.get_pending_deposits.return_value = [queued(deposit)]

    handle(watcher, [deposit])

    registry = watcher.consensus.post_validators_by_ids.call_args.kwargs
    queue = watcher.consensus.get_pending_deposits.call_args.kwargs
    assert registry['timeout'] == REGISTRY_TIMEOUT_SECONDS
    assert queue['timeout'] == QUEUE_TIMEOUT_SECONDS
    assert [registry['retry_strategy'].total, queue['retry_strategy'].total] == [retries, retries]


def test_hanging_first_node_leaves_time_for_the_second(watcher: WatcherStub, key: Key, lido_wc: str, foreign_wc: str):
    thief, deposit = key.deposit(foreign_wc, amount=1 * ETH), key.deposit(lido_wc, index=1)
    hanging, healthy = BeaconNodeFake().start(), BeaconNodeFake().start()
    hanging.hanging = ('/validators', '/pending_deposits')
    healthy.pending_deposits = [asdict(queued(thief)), asdict(queued(deposit))]
    watcher.consensus = ConsensusClient([hanging.url, healthy.url])
    try:
        handle(watcher, [deposit])
    finally:
        hanging.stop()
        healthy.stop()

    [alert] = watcher.alertmanager.sent_alerts
    assert alert.labels.alertname.startswith(FRONT_RUN)
