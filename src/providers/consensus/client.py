import time
from http import HTTPStatus
from typing import Callable, Literal, Optional, Union

import json_stream.requests
from json_stream import to_standard_types
from json_stream.base import TransientStreamingJSONList
from requests import Response
from urllib3 import Retry

from src.metrics.logging import logging
from src.metrics.prometheus.basic import CL_REQUESTS_DURATION
from src.metrics.prometheus.rpc import LAYER_CL
from src.providers.consensus.typings import (
    BeaconSpecResponse,
    BlockDetailsResponse,
    BlockHeaderResponseData,
    BlockRootResponse,
    GenesisResponse,
    PendingConsolidation,
    PendingDeposit,
    Validator,
)
from src.providers.http_provider import HTTPProvider, NotOkResponse
from src.typings import BlockRoot, Infinity, SlotNumber
from src.variables import (
    CL_REQUEST_RETRY_COUNT,
    CL_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS,
    CL_REQUEST_TIMEOUT,
)

logger = logging.getLogger(__name__)


LiteralState = Literal['head', 'genesis', 'finalized', 'justified']

# Mainnet, December 2026: 3.4k entries, 1.5 MB, read in 0.2 s; parsing costs ~31 us an entry, so the budget holds ~250k
PENDING_DEPOSITS_BUDGET_SECONDS = 8.0
# Per socket read; the first byte came in 0.1-0.15 s
PENDING_DEPOSITS_READ_TIMEOUT_SECONDS = 3.0


class ConsensusClient(HTTPProvider):
    """
    API specifications can be found here
    https://ethereum.github.io/beacon-APIs/

    state_id
    State identifier. Can be one of: "head" (canonical head in node's view), "genesis", "finalized", "justified", <slot>, <hex encoded stateRoot with 0x prefix>.
    """

    PROMETHEUS_HISTOGRAM = CL_REQUESTS_DURATION
    RPC_LAYER = LAYER_CL

    HTTP_REQUEST_TIMEOUT: float = CL_REQUEST_TIMEOUT
    HTTP_REQUEST_RETRY_COUNT = CL_REQUEST_RETRY_COUNT
    HTTP_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS = CL_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS

    API_GET_BLOCK_ROOT = 'eth/v1/beacon/blocks/{}/root'
    API_GET_BLOCK_HEADER = 'eth/v1/beacon/headers/{}'
    API_GET_BLOCK_DETAILS = 'eth/v2/beacon/blocks/{}'
    API_GET_VALIDATORS = 'eth/v1/beacon/states/{}/validators'
    API_GET_PENDING_CONSOLIDATIONS = 'eth/v1/beacon/states/{}/pending_consolidations'
    API_GET_PENDING_DEPOSITS = 'eth/v1/beacon/states/{}/pending_deposits'
    API_GET_SPEC = 'eth/v1/config/spec'
    API_GET_GENESIS = 'eth/v1/beacon/genesis'
    API_GET_EVENTS = 'eth/v1/events'

    def get_config_spec(self, timeout: Optional[float] = None, retry_strategy: Optional[Retry] = None):
        """Spec: https://ethereum.github.io/beacon-APIs/#/Config/getSpec"""
        data, _ = self.get(self.API_GET_SPEC, timeout=timeout, retry_strategy=retry_strategy)
        if not isinstance(data, dict):
            raise ValueError("Expected mapping response from getSpec")
        return BeaconSpecResponse.from_response(**data)

    def get_deposit_chain_id(self) -> int:
        """The chain this endpoint follows. Read once at startup — it cannot change under a running process."""
        return int(self.get_config_spec().DEPOSIT_CHAIN_ID)

    def get_genesis(self):
        """
        Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getGenesis
        """
        data, _ = self.get(self.API_GET_GENESIS)
        if not isinstance(data, dict):
            raise ValueError("Expected mapping response from getGenesis")
        return GenesisResponse.from_response(**data)

    def get_block_root(self, state_id: Union[SlotNumber, BlockRoot, LiteralState]) -> BlockRootResponse:
        """
        Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getBlockRoot

        There is no cache because this method is used to get finalized and head blocks.
        """
        data, _ = self.get(
            self.API_GET_BLOCK_ROOT,
            path_params=(state_id,),
            force_raise=self.__raise_last_missed_slot_error,
        )
        if not isinstance(data, dict):
            raise ValueError("Expected mapping response from getBlockRoot")
        return BlockRootResponse.from_response(**data)

    def get_block_header(
        self,
        state_id: Union[SlotNumber, BlockRoot, LiteralState],
        force_use_fallback_callback: Callable[..., bool] = lambda _: False,
    ) -> BlockHeaderResponseData:
        """Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getBlockHeader"""
        # Set special timeout and retry params for this method.
        # It is used for `slashings` handler
        data, _ = self.get(
            self.API_GET_BLOCK_HEADER,
            path_params=(state_id,),
            force_raise=self.__raise_last_missed_slot_error,
            force_use_fallback=force_use_fallback_callback,
            timeout=1.5,
            retry_strategy=Retry(
                total=1, backoff_factor=0.5, status_forcelist=self.HTTP_REQUEST_RETRY_STATUS_FORCELIST
            ),
        )
        if not isinstance(data, dict):
            raise ValueError("Expected mapping response from getBlockHeader")
        resp = BlockHeaderResponseData.from_response(**data)
        return resp

    def get_block_details(self, state_id: Union[SlotNumber, BlockRoot, LiteralState]) -> BlockDetailsResponse:
        """Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getBlockV2"""
        # Set special timeout and retry params for this method.
        # It is used for `head` request
        data, meta = self.get(
            self.API_GET_BLOCK_DETAILS,
            path_params=(state_id,),
            force_raise=self.__raise_last_missed_slot_error,
            timeout=1.5,
            retry_strategy=Retry(
                total=1, backoff_factor=0.5, status_forcelist=self.HTTP_REQUEST_RETRY_STATUS_FORCELIST
            ),
        )
        if not isinstance(data, dict):
            raise ValueError("Expected mapping response from getBlockV2")
        # The fork name is returned next to `data`, not inside it
        return BlockDetailsResponse.from_response(**{**data, 'version': meta.get('version', '')})

    def get_validators(
        self, state_id: Union[SlotNumber, BlockRoot, LiteralState], validator_pubkeys: list[str]
    ) -> list[Validator]:
        """Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getStateValidators"""

        data, _ = self.get(
            self.API_GET_VALIDATORS,
            path_params=(state_id,),
            query_params={'id': ",".join(validator_pubkeys)},
            force_raise=self.__raise_last_missed_slot_error,
            timeout=2.5,
            retry_strategy=Retry(
                total=1, backoff_factor=0.5, status_forcelist=self.HTTP_REQUEST_RETRY_STATUS_FORCELIST
            ),
        )
        if not isinstance(data, list):
            raise ValueError("Expected list response from getStateValidators")
        return list(Validator.from_response(**item) for item in data)

    def post_validators_by_ids(
        self,
        state_id: Union[SlotNumber, BlockRoot, LiteralState],
        validator_ids: list[str],
        timeout: Optional[float] = None,
        retry_strategy: Optional[Retry] = None,
    ) -> list[Validator]:
        """Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/postStateValidators"""

        # The request only reads, but urllib3 retries no POST unless told to
        retry = (retry_strategy or self.default_retry_strategy).new(
            allowed_methods=Retry.DEFAULT_ALLOWED_METHODS | {'POST'}
        )
        data, _ = self.post(
            self.API_GET_VALIDATORS,
            path_params=(state_id,),
            query_body={'ids': validator_ids},
            force_raise=self.__raise_last_missed_slot_error,
            timeout=timeout,
            retry_strategy=retry,
        )
        if not isinstance(data, list):
            raise ValueError("Expected list response from postStateValidators")
        return list(Validator.from_response(**item) for item in data)

    def get_pending_consolidations(
        self, state_id: Union[SlotNumber, BlockRoot, LiteralState]
    ) -> list[PendingConsolidation]:
        """Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getPendingConsolidations"""

        data, _ = self.get(
            self.API_GET_PENDING_CONSOLIDATIONS,
            path_params=(state_id,),
            force_raise=self.__raise_last_missed_slot_error,
            timeout=4.5,
            retry_strategy=Retry(
                total=1, backoff_factor=0.5, status_forcelist=self.HTTP_REQUEST_RETRY_STATUS_FORCELIST
            ),
        )
        if not isinstance(data, list):
            raise ValueError("Expected list response from getPendingConsolidations")
        return list(PendingConsolidation.from_response(**item) for item in data)

    def get_pending_deposits(
        self,
        state_id: Union[SlotNumber, BlockRoot, LiteralState],
        pubkeys: set[str],
        budget_seconds: float = PENDING_DEPOSITS_BUDGET_SECONDS,
    ) -> list[PendingDeposit]:
        """
        Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getPendingDeposits

        Entries of the given pubkeys only, in queue order. The queue is streamed: the endpoint has no filter.
        A read that takes longer than `budget_seconds`, plus one socket timeout at most, raises `TimeoutError`.
        """
        started = time.monotonic()
        stream = self.get_stream(
            self.API_GET_PENDING_DEPOSITS,
            path_params=(state_id,),
            force_raise=self.__raise_last_missed_slot_error,
            timeout=PENDING_DEPOSITS_READ_TIMEOUT_SECONDS,
            retry_strategy=Retry(
                total=1, backoff_factor=0.5, status_forcelist=self.HTTP_REQUEST_RETRY_STATUS_FORCELIST
            ),
        )
        wanted = {pubkey.lower() for pubkey in pubkeys}
        entries = []
        with stream:
            for item in json_stream.requests.load(stream)['data']:
                if time.monotonic() - started > budget_seconds:
                    raise TimeoutError(f'Pending deposits were not read in {budget_seconds} seconds')
                entry = to_standard_types(item)
                if entry['pubkey'].lower() in wanted:
                    entries.append(PendingDeposit.from_response(**entry))
        return entries

    def get_validators_stream(self, slot_number: SlotNumber | LiteralState) -> Response:
        """Spec: https://ethereum.github.io/beacon-APIs/#/Beacon/getStateValidators"""
        stream = self.get_stream(
            self.API_GET_VALIDATORS,
            path_params=(slot_number,),
        )
        return stream

    def get_chain_reorg_stream(self) -> Response:
        """Spec: https://consensys.github.io/teku/#tag/Events/operation/getEvents"""
        stream = self.get_stream(
            self.API_GET_EVENTS,
            query_params={"topics": "chain_reorg"},
            timeout=Infinity,
            headers={'Accept': 'text/event-stream'},
        )
        return stream

    @staticmethod
    def parse_validators(data: TransientStreamingJSONList, current_indexes: dict[str, str]) -> dict[str, str]:
        for validator in data.persistent():
            if (index := validator['index']) in current_indexes:
                continue
            current_indexes[index] = validator['validator']['pubkey']
        return current_indexes

    def __raise_last_missed_slot_error(self, errors: list[Exception]) -> Exception | None:
        """
        Prioritize NotOkResponse before other exceptions (ConnectionError, TimeoutError).
        If status is 404 slot is missed and this should be handled correctly.
        """
        if len(errors) == len(self.hosts):
            for error in errors:
                if isinstance(error, NotOkResponse) and error.status == HTTPStatus.NOT_FOUND:
                    return error

        return None
