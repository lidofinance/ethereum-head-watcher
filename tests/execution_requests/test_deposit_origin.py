from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from hexbytes import HexBytes
from web3 import Web3

from src.providers.consensus.typings import DepositRequest
from src.utils.deposit_origin import (
    ROUTER_DEPOSITED_TOPIC,
    ROUTER_ETH_RECEIVED_TOPIC,
    ROUTER_TOP_UP_TOPIC,
    DepositLogSources,
    Origin,
    deposit_origins,
)
from tests.execution_requests.test_deposits import (
    DEPOSIT_CONTRACT,
    EL_BLOCK_HASH,
    ETH,
    LIDO_TX,
    STAKING_ROUTER,
    Key,
    credentials,
    deposit_log,
    eth_received_log,
    router_log,
)
from tests.execution_requests.helpers import gen_random_address


@pytest.fixture
def lido_wc() -> str:
    return credentials(gen_random_address())


@pytest.mark.parametrize(
    'signature, topic',
    [
        ('StakingRouterETHDeposited(uint256,uint256)', ROUTER_DEPOSITED_TOPIC),
        ('StakingRouterETHTopUp(uint256,uint256)', ROUTER_TOP_UP_TOPIC),
        ('DepositableEthReceived(uint256)', ROUTER_ETH_RECEIVED_TOPIC),
    ],
)
def test_router_event_topics(signature: str, topic: str):
    assert '0x' + Web3.keccak(text=signature).hex().removeprefix('0x') == topic


def origins_of(logs: list[dict], deposits: list[DepositRequest]) -> list[Origin]:
    web3 = SimpleNamespace(eth=SimpleNamespace(get_logs=MagicMock(return_value=logs)))
    sources = DepositLogSources(deposit_contract=DEPOSIT_CONTRACT, staking_router=STAKING_ROUTER)
    found = deposit_origins(web3, sources, EL_BLOCK_HASH, deposits)
    return [found[d.index] for d in deposits]


def test_deposits_after_the_router_batch_are_not_lido(lido_wc: str):
    """`DepositSecurityModule.depositBufferedEther` called from a contract that deposits on its own afterwards"""
    ours = [Key.random().deposit(lido_wc, index=i) for i in range(2)]
    theirs = Key.random().deposit(lido_wc, amount=1 * ETH, index=2)
    logs = [
        router_log(LIDO_TX, keys=2),
        eth_received_log(LIDO_TX),
        *(deposit_log(d, LIDO_TX) for d in ours),
        deposit_log(theirs, LIDO_TX),
    ]

    assert origins_of(logs, [*ours, theirs]) == [Origin.LIDO, Origin.LIDO, Origin.OTHER]


def test_deposit_before_the_router_event_is_not_lido(lido_wc: str):
    theirs, ours = Key.random().deposit(lido_wc, index=0), Key.random().deposit(lido_wc, index=1)
    logs = [deposit_log(theirs, LIDO_TX), router_log(LIDO_TX), deposit_log(ours, LIDO_TX)]

    assert origins_of(logs, [theirs, ours]) == [Origin.OTHER, Origin.LIDO]


def test_top_ups_are_matched_by_their_sum(lido_wc: str):
    theirs = Key.random().deposit(lido_wc, amount=1 * ETH, index=0)
    top_ups = [Key.random().deposit(lido_wc, amount=a * ETH, index=i + 1, valid=False) for i, a in enumerate((2, 3))]
    logs = [
        deposit_log(theirs, LIDO_TX),
        eth_received_log(LIDO_TX),
        *(deposit_log(d, LIDO_TX) for d in top_ups),
        router_log(LIDO_TX, topic=ROUTER_TOP_UP_TOPIC, amount=5 * ETH * 10**9),
    ]

    assert origins_of(logs, [theirs, *top_ups]) == [Origin.OTHER, Origin.LIDO, Origin.LIDO]


@pytest.mark.parametrize(
    'router',
    [
        pytest.param(router_log(LIDO_TX, keys=3), id='fewer deposits than the event says'),
        pytest.param(router_log(LIDO_TX, amount=33 * ETH * 10**9), id='amount not a multiple of 32 ETH'),
        pytest.param(
            router_log(LIDO_TX, topic=ROUTER_TOP_UP_TOPIC, amount=4 * ETH * 10**9), id='top-ups do not add up'
        ),
    ],
)
def test_router_logs_that_do_not_account_for_the_deposits(lido_wc: str, router: dict):
    deposits = [Key.random().deposit(lido_wc, index=i) for i in range(2)]
    if router['topics'][0] == HexBytes(ROUTER_TOP_UP_TOPIC):
        logs = [*(deposit_log(d, LIDO_TX) for d in deposits), router]
    else:
        logs = [router, *(deposit_log(d, LIDO_TX) for d in deposits)]

    assert origins_of(logs, deposits) == [Origin.UNMATCHED, Origin.UNMATCHED]


def test_unknown_router_event_leaves_the_rest_unmatched(lido_wc: str):
    ours, rest = Key.random().deposit(lido_wc, index=0), Key.random().deposit(lido_wc, amount=1 * ETH, index=1)
    logs = [
        router_log(LIDO_TX),
        deposit_log(ours, LIDO_TX),
        router_log(LIDO_TX, topic='0x' + '1b' * 32),
        deposit_log(rest, LIDO_TX),
    ]

    assert origins_of(logs, [ours, rest]) == [Origin.LIDO, Origin.UNMATCHED]


def test_router_batch_of_deposits_of_another_amount_is_unmatched(lido_wc: str):
    deposit = Key.random().deposit(lido_wc, amount=1 * ETH)

    assert origins_of([router_log(LIDO_TX), deposit_log(deposit, LIDO_TX)], [deposit]) == [Origin.UNMATCHED]


def test_deposit_claimed_by_two_router_events_is_unmatched(lido_wc: str):
    deposit = Key.random().deposit(lido_wc)
    logs = [
        router_log(LIDO_TX),
        deposit_log(deposit, LIDO_TX),
        router_log(LIDO_TX, topic=ROUTER_TOP_UP_TOPIC, amount=32 * ETH * 10**9),
    ]

    assert origins_of(logs, [deposit]) == [Origin.UNMATCHED]
