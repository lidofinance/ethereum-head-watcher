import json
import logging
import threading
import time
from dataclasses import asdict
from functools import cached_property
from typing import Optional

import json_stream.requests
import sseclient
from unsync import Unfuture, unsync
from urllib3 import Retry

from src import variables
from src.constants import SECONDS_PER_SLOT, SLOTS_PER_EPOCH
from src.handlers.handler import WatcherHandler
from src.keys_source.base_source import BaseSource, NamedKey
from src.metrics.healthcheck_server import pulse
from src.metrics.prometheus.duration_meter import duration_meter
from src.metrics.prometheus.watcher import (
    KEYS_SOURCE_SLOT_NUMBER,
    SLOT_NUMBER,
    VALIDATORS_INDEX_SLOT_NUMBER,
)
from src.providers.alertmanager.client import AlertmanagerClient
from src.providers.consensus.client import ConsensusClient
from src.providers.consensus.typings import ChainReorgEvent, FullBlockInfo
from src.providers.http_provider import NotOkResponse
from src.utils.decorators import thread_as_daemon
from src.utils.deposit_origin import DepositLogSources
from src.utils.execution_requests import (
    ExecutionRequestsContext,
    resolve_execution_requests,
)
from src.variables import CYCLE_SLEEP_IN_SECONDS, SLOTS_RANGE
from src.web3py.typings import Web3

logger = logging.getLogger()

KEEP_MAX_HANDLED_BLOCKS_COUNT = 96  # Keep only the last 96 slots (3 epochs) for chain reorgs check
MAX_VALIDATORS_INDEX_FETCH_REQUESTS = 50
DEPOSIT_LOG_SOURCES_TIMEOUT_SECONDS = 3.0


class Watcher:
    def __init__(self, handlers: list[WatcherHandler], keys_source: BaseSource, web3: Web3 | None = None):
        # Init
        self.execution: Web3 | None = web3
        self.consensus: ConsensusClient = ConsensusClient(variables.CONSENSUS_CLIENT_URI)
        self.keys_source: BaseSource = keys_source
        self.alertmanager: AlertmanagerClient = AlertmanagerClient(variables.ALERTMANAGER_URI)
        genesis = self.consensus.get_genesis()
        self.genesis_time: int = int(genesis.genesis_time)
        # Deposit signatures are made over the genesis fork version, whatever fork the chain is at
        self.genesis_fork_version: bytes = bytes.fromhex(genesis.genesis_fork_version.removeprefix('0x'))
        self.handlers: list[WatcherHandler] = handlers
        # Tasks
        self.validators_updater: Unfuture = None
        self.keys_updater: Unfuture = None
        self.chain_reorg_event_listener: threading.Thread | None = None
        self.user_keys: dict[str, NamedKey] = {}
        self.indexed_validators_keys: dict[str, str] = {}
        self._validators_index_slot: int | None = None
        self.chain_reorgs: dict[str, ChainReorgEvent] = {}
        self._chain_reorgs_lock = threading.Lock()
        self.handled_blocks: list[FullBlockInfo] = []
        self.disable_unexpected_exit_alerts: list[str] = variables.DISABLE_UNEXPECTED_EXIT_ALERTS
        self._execution_requests: tuple[str, ExecutionRequestsContext] | None = None

    def run_cycle(self, slot_to_handle: str = 'head') -> bool:
        """One pass: read the head, handle it if it moved, return whether it did. No sleep, so a test can call it."""
        current_head = self._get_header_full_info(slot_to_handle)
        if not current_head:
            logger.debug({'msg': f'No new head, waiting {CYCLE_SLEEP_IN_SECONDS} seconds'})
            return False

        if self.keys_updater is None or self.keys_updater.done():
            self.keys_updater = self._update_user_keys(current_head)
        if self.validators_updater is None or self.validators_updater.done():
            self.validators_updater = self._update_validators()

        if not self._keys_loaded():
            # A head handled before the first load would miss every event of our validators, and the first pulse opens
            # readiness. The head stays unhandled, so the next cycle retries it.
            self.keys_updater.result()
            self.validators_updater.result()
            if not self._keys_loaded():
                logger.warning({'msg': f'Keys are not loaded, head [{current_head.header.message.slot}] is not handled'})
                return False

        logger.info({'msg': f'New head [{current_head.header.message.slot}]'})

        # ATTENTION! While we handle current head, new head could be happened
        # We should keep eye on handler execution time
        self._handle_head(current_head)

        SLOT_NUMBER.set(current_head.header.message.slot)
        # Only a handled head counts as progress, so that an error loop can not keep the container alive: the head cycle
        # swallows its exceptions and would retry forever
        pulse()
        logger.info({'msg': f'Head [{current_head.header.message.slot}] is handled'})
        return True

    def run(self, slots_range: Optional[str] = SLOTS_RANGE):
        logger.info({'msg': f'Watcher started. Handlers: {[handler.__class__.__name__ for handler in self.handlers]}'})

        if slots_range is not None:
            start, end = slots_range.split('-')
            for slot in range(int(start), int(end) + 1):
                try:
                    self.run_cycle(str(slot))
                except NotOkResponse as e:
                    if e.status == 404:
                        pass
                # A missed slot is a 404 before `run_cycle` schedules the updaters; waiting on them
                # unconditionally turns the first missed slot of a range into an AttributeError.
                if self.keys_updater is not None:
                    self.keys_updater.result()
                if self.validators_updater is not None:
                    self.validators_updater.result()
                time.sleep(CYCLE_SLEEP_IN_SECONDS)
        else:
            while True:
                try:
                    # Run event listener task very first time or re-run after error
                    if self.chain_reorg_event_listener is None or not self.chain_reorg_event_listener.is_alive():
                        self.chain_reorg_event_listener = self.listen_chain_reorg_event()
                    self.run_cycle()
                except Exception as e:  # pylint: disable=broad-except
                    logger.error({'msg': 'Error while handling head', 'exception': str(e)})
                time.sleep(CYCLE_SLEEP_IN_SECONDS)

    def _keys_loaded(self) -> bool:
        """Whether both our keys and the validator index have loaded at least once"""
        return bool(self.user_keys) and bool(self.indexed_validators_keys)

    def execution_requests(self, head: FullBlockInfo) -> ExecutionRequestsContext:
        """Execution requests applied to the state while `head` was being processed, resolved once per head"""
        if self._execution_requests is None or self._execution_requests[0] != head.root:
            self._execution_requests = (head.root, resolve_execution_requests(self, head))
        return self._execution_requests[1]

    @duration_meter()
    def _handle_head(self, head: FullBlockInfo):
        # Resolve before the handlers start: they run in parallel and would race for it otherwise
        self.execution_requests(head)
        tasks = [h.handle(self, head) for h in self.handlers]
        for t in tasks:
            t.result()
        self.handled_blocks.append(head)
        if len(self.handled_blocks) > KEEP_MAX_HANDLED_BLOCKS_COUNT:
            self.handled_blocks.pop(0)

    @unsync
    @duration_meter()
    def _update_validators(self):
        """
        If current time it's the end of epoch - new validators will be added to the active set
        At this moment there is no new head, but we should get validators by slot anyway
        https://github.com/ethereum/consensus-specs/blob/dev/specs/phase0/beacon-chain.md#registry-updates
        """
        now = time.time()
        diff = now - self.genesis_time
        slot = int(diff / SECONDS_PER_SLOT)
        # A head that is not handled is retried every cycle, so one boundary slot can call this a dozen times
        if self.indexed_validators_keys and (slot % SLOTS_PER_EPOCH != 0 or slot == self._validators_index_slot):
            return
        logger.info({'msg': 'Updating indexed validators keys'})
        if variables.VALIDATORS_INDEX_INCREMENTAL and self.indexed_validators_keys:
            updated = self._update_validators_incremental()
        else:
            updated = self._update_validators_full()
        if not updated:
            return

        logger.info({'msg': f'Indexed validators keys updated: [{len(self.indexed_validators_keys)}]'})
        self._validators_index_slot = slot
        VALIDATORS_INDEX_SLOT_NUMBER.set(slot)

    def _update_validators_full(self) -> bool:
        try:
            stream = self.consensus.get_validators_stream('head')
            self.indexed_validators_keys = ConsensusClient.parse_validators(
                json_stream.requests.load(stream)['data'], self.indexed_validators_keys
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error({'msg': f'Error while getting validators: {e}'})
            return False
        return True

    def _update_validators_incremental(self) -> bool:
        """
        The validator registry is append-only (index and pubkey immutable once assigned),
        so we only fetch unknown indexes, plus re-fetch a small tail of recent indexes to handle reorgs near the head.
        """
        try:
            max_known = max((int(index) for index in self.indexed_validators_keys), default=-1)
            if len(self.indexed_validators_keys) != max_known + 1:
                # Holes below max_known (e.g. interrupted full scan) would never be healed by the windowed fetch
                logger.warning({'msg': 'Validators index is not contiguous. Fall back to full scan'})
            else:
                # Start a tail below the head: one contiguous pass both re-fetches the
                # recent tail (reorg protection) and discovers new validators.
                tail = max(variables.VALIDATORS_INDEX_REFETCH_TAIL, 0)
                self._fetch_validators_from(max(0, max_known + 1 - tail))
                return True
        except Exception as e:  # pylint: disable=broad-except
            logger.warning({'msg': f'Error while incremental validators update: {e}. Fall back to full scan'})
        return self._update_validators_full()

    def _fetch_validators_from(self, start_index: int):
        """
        Fetch validators from start_index in chunks until the first short or empty page (= end of registry).
        """
        chunk_size = max(variables.VALIDATORS_INDEX_CHUNK_SIZE, 1)
        next_index = start_index
        for _ in range(MAX_VALIDATORS_INDEX_FETCH_REQUESTS):
            validator_ids = [str(index) for index in range(next_index, next_index + chunk_size)]
            validators = self.consensus.post_validators_by_ids('head', validator_ids)
            if len(validators) > chunk_size:
                raise RuntimeError(
                    f'postStateValidators returned {len(validators)} rows for {chunk_size} requested ids '
                    f'from index {next_index}; node is ignoring the id filter'
                )
            self.indexed_validators_keys.update((v.index, v.validator.pubkey) for v in validators)
            if len(validators) < chunk_size:
                return
            next_index += chunk_size
        raise RuntimeError(
            f'Validators index scan exceeded {MAX_VALIDATORS_INDEX_FETCH_REQUESTS} requests '
            f'from index {start_index}; node may be ignoring the id filter'
        )

    @unsync
    @duration_meter()
    def _update_user_keys(self, block: FullBlockInfo) -> None:
        """Return dict with `publickey` as key and `NamedKey` as value"""
        try:
            new_keys = self.keys_source.update_keys()
        except Exception as e:  # pylint: disable=broad-except
            logger.error({'msg': 'Can not update user keys', 'exception': str(e)})
            return
        if new_keys:
            self.user_keys = new_keys
            logger.warning({'msg': f'User keys updated: [{len(self.user_keys)}]'})
        KEYS_SOURCE_SLOT_NUMBER.set(int(block.header.message.slot))

    @duration_meter()
    def _get_header_full_info(self, slot=None) -> FullBlockInfo | None:
        def force_use_fallback_callback(result) -> bool:
            """Callback that will be called if we can't get valid head block from beacon node"""
            data, _ = result
            diff = time.time() - ((int(data['header']['message']['slot']) * SECONDS_PER_SLOT) + self.genesis_time)
            if len(self.handled_blocks) > 0 and diff > SECONDS_PER_SLOT * 4:
                # head didn't change for more than 4 slots (1/8 of epoch)
                return True
            return False

        slot = slot or 'head'

        current_head = self.consensus.get_block_header(
            slot, force_use_fallback_callback if slot == 'head' else lambda _: False
        )
        # Blocks are told apart by root rather than by slot: a reorg replaces the block of a slot that has already been
        # handled, and the replacement is the canonical one whose operations have to be checked. Matching against every
        # handled block, not just the last one, keeps a reorg back to an earlier branch from being handled twice.
        if any(handled.root == current_head.root for handled in self.handled_blocks):
            return None
        current_block = self.consensus.get_block_details(current_head.root)
        return FullBlockInfo(**asdict(current_head), **asdict(current_block))

    @thread_as_daemon
    def listen_chain_reorg_event(self):
        try:
            logger.info({'msg': 'Listening chain reorg events'})
            response = self.consensus.get_chain_reorg_stream()
            client = sseclient.SSEClient(response)
            for event in client.events():
                logger.warning({'msg': f'Chain reorg event: {event.data}'})
                event = ChainReorgEvent.from_response(**json.loads(event.data))
                with self._chain_reorgs_lock:
                    self.chain_reorgs[event.slot] = event
        except Exception as e:  # pylint: disable=broad-except
            logger.error({'msg': 'Error while listening chain reorg events', 'exception': str(e)})

    def pending_chain_reorgs(self) -> list[ChainReorgEvent]:
        """Reorg events the listener has seen and nobody has handled yet"""
        with self._chain_reorgs_lock:
            return [*self.chain_reorgs.values()]

    def drop_chain_reorg(self, event: ChainReorgEvent) -> None:
        """
        Forget a reorg event that has been handled.

        Drops the event itself rather than everything stored for its slot: the listener may have put a newer reorg of
        the same slot in its place while this one was being handled, and that one still has to be handled.
        """
        with self._chain_reorgs_lock:
            if self.chain_reorgs.get(event.slot) is event:
                del self.chain_reorgs[event.slot]

    @cached_property
    def valid_withdrawal_addresses(self):
        addresses = set(variables.VALID_WITHDRAWAL_ADDRESSES)
        if not addresses and self.execution:
            addresses = {self.execution.lido_contracts.lido_locator.functions.withdrawalVault().call().lower()}
        return addresses

    @cached_property
    def deposit_log_sources(self) -> DepositLogSources | None:
        """Contracts whose logs tell a Lido deposit, None without an execution layer"""
        if self.execution is None:
            return None
        return DepositLogSources(
            # Read on the first head with a deposit to our credentials, so not with the minutes of the client defaults
            deposit_contract=self.consensus.get_config_spec(
                timeout=DEPOSIT_LOG_SOURCES_TIMEOUT_SECONDS, retry_strategy=Retry(total=0)
            ).DEPOSIT_CONTRACT_ADDRESS,
            staking_router=self.execution.lido_contracts.lido_locator.functions.stakingRouter().call(),
        )
