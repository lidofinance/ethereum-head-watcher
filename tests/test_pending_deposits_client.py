import pytest
from urllib3 import Retry

from src.providers.consensus.client import ConsensusClient
from src.providers.http_provider import NotOkResponse
from tests.node_fake import BeaconNodeFake

OURS = '0x' + 'a1' * 48
OTHER = '0x' + 'b2' * 48


def entry(pubkey: str, amount: str) -> dict:
    return {
        'pubkey': pubkey,
        'withdrawal_credentials': '0x01' + '00' * 31,
        'amount': amount,
        'signature': '0x' + '00' * 96,
        'slot': '1',
    }


@pytest.fixture
def node():
    fake = BeaconNodeFake().start()
    yield fake
    fake.stop()


def test_only_entries_of_the_given_keys_are_kept_in_queue_order(node):
    node.pending_deposits = [entry(OURS, '1'), entry(OTHER, '2'), entry(OURS.upper().replace('0X', '0x'), '3')]

    entries = ConsensusClient([node.url]).get_pending_deposits('0x' + '11' * 32, {OURS})

    assert [e.amount for e in entries] == ['1', '3']
    assert node.requests['states/{state}/pending_deposits'] == 1


def test_empty_queue(node):
    assert not ConsensusClient([node.url]).get_pending_deposits('head', {OURS})


def test_second_node_is_asked_when_the_first_drops_the_body(node):
    node.pending_deposits = [entry(OURS, '1')]
    broken = BeaconNodeFake().start()
    broken.pending_deposits = [entry(OURS, '1')]
    broken.truncated = ('/pending_deposits',)
    try:
        entries = ConsensusClient([broken.url, node.url]).get_pending_deposits('head', {OURS}, timeout=2)
    finally:
        broken.stop()

    assert [e.amount for e in entries] == ['1']
    assert broken.requests['states/{state}/pending_deposits'] == 1


def test_post_of_validators_is_retried_with_the_strategy_of_the_caller(node):
    """urllib3 does not retry a POST by default, and this one only reads"""
    node.validators = {'0': OURS}
    node.post_validators_statuses = [503]

    validators = ConsensusClient([node.url]).post_validators_by_ids(
        'head', [OURS], retry_strategy=Retry(total=1, status_forcelist=[503])
    )

    assert [v.validator.pubkey for v in validators] == [OURS]
    assert node.requests['POST states/{state}/validators'] == 2


def test_post_of_validators_is_not_retried_by_default(node):
    """The next node is asked instead"""
    node.validators = {'0': OURS}
    node.post_validators_statuses = [503]

    with pytest.raises(NotOkResponse):
        ConsensusClient([node.url]).post_validators_by_ids('head', [OURS])

    assert node.requests['POST states/{state}/validators'] == 1
