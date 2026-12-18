import pytest

from src.providers.consensus.client import ConsensusClient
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


def test_a_read_over_the_budget_fails(node):
    node.pending_deposits = [entry(OTHER, str(i)) for i in range(100)]

    with pytest.raises(TimeoutError):
        ConsensusClient([node.url]).get_pending_deposits('head', {OURS}, budget_seconds=0)
