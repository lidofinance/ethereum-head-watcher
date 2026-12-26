from dataclasses import dataclass
from unittest.mock import MagicMock

from src.keys_source.base_source import BaseSource, NamedKey
from src.providers.alertmanager.typings import AlertBody
from src.providers.consensus.typings import FullBlockInfo
from src.utils.execution_requests import (
    ExecutionRequestsContext,
    resolve_execution_requests,
)
from tests.execution_requests.helpers import gen_random_address, gen_random_pubkey


@dataclass
class TestValidator:
    __test__ = False
    pubkey: str
    withdrawal_address: str

    @staticmethod
    def random():
        return TestValidator(pubkey=gen_random_pubkey(), withdrawal_address=gen_random_address())


class AlertmanagerStub:
    sent_alerts: list[AlertBody]

    def __init__(self):
        self.sent_alerts = []

    def send_alerts(self, alerts: list[AlertBody]):
        self.sent_alerts.extend(alerts)


class ConsensusClientStub:
    def __init__(self):
        self.hosts = ['http://node']
        self.get_validators = MagicMock(return_value=[])
        self.get_pending_consolidations = MagicMock(return_value=[])
        self.get_pending_deposits = MagicMock(return_value=[])
        self.post_validators_by_ids = MagicMock(return_value=[])
        self.get_block_details = MagicMock(return_value=None)


class WatcherStub:
    alertmanager: AlertmanagerStub
    consensus: ConsensusClientStub
    user_keys: dict[str, NamedKey]
    indexed_validators_keys: dict[str, str]
    valid_withdrawal_addresses: set[str]
    keys_source: BaseSource
    handled_blocks: list
    execution: object
    genesis_time: int
    genesis_fork_version: bytes

    def __init__(
        self,
        user_keys: dict[str, NamedKey] = None,
        indexed_validators_keys: dict[str, str] = None,
        valid_withdrawal_addresses: set[str] = None,
        keys_source: BaseSource = None,
    ):
        self.alertmanager = AlertmanagerStub()
        self.consensus = ConsensusClientStub()
        self.user_keys = user_keys or {}
        self.indexed_validators_keys = indexed_validators_keys or {}
        self.valid_withdrawal_addresses = valid_withdrawal_addresses or set()
        self.keys_source = keys_source or {}
        self.handled_blocks = []
        self.execution = None
        self.genesis_time = 1606824023
        self.genesis_fork_version = bytes(4)

    def execution_requests(self, head: FullBlockInfo) -> ExecutionRequestsContext:
        """Resolved the same way the real watcher does, so handler tests cover the resolution too"""
        return resolve_execution_requests(self, head)
