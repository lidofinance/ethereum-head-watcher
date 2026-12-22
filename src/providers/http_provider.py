import logging
import threading
import time
from abc import ABC
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from typing import Any, Callable, Hashable, Iterator, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse

import json_stream
from prometheus_client import Histogram
from requests import Response, Session
from requests.adapters import HTTPAdapter
from urllib3 import Retry

from src.metrics.prometheus.rpc import RESULT_FAIL, RESULT_SUCCESS, observe_rpc_request
from src.typings import InfinityType
from src.utils.build import user_agent
from src.utils.urls import mask_urls_in

logger = logging.getLogger(__name__)

STREAM_CHUNK_BYTES = 10 * 1024
STREAM_TAIL_LIMIT_BYTES = 64 * 1024


@contextmanager
def streamed_json(response: Response) -> Iterator[Any]:
    """
    Parses a streamed JSON body and closes it so that its connection goes back to the pool.

    The parser stops at the end of the value it was asked for, and a body that is not read to the end loses its
    socket on close. So once parsing is done the rest is read, up to about `STREAM_TAIL_LIMIT_BYTES`; a longer tail is
    left unread and costs the socket. Not for an endless stream (SSE).
    """
    with response:
        yield json_stream.load(iter(partial(response.raw.read, STREAM_CHUNK_BYTES, decode_content=True), b''))
        tail = 0
        while tail < STREAM_TAIL_LIMIT_BYTES and (chunk := response.raw.read(STREAM_CHUNK_BYTES, decode_content=True)):
            tail += len(chunk)


@dataclass
class RpcObservation:
    """The part of a round trip that is only known once the response is in hand."""

    status: int | None = None


class NoHostsProvided(Exception):
    pass


class ForceUseFallback(Exception):
    pass


class NotOkResponse(Exception):
    status: int
    text: str

    def __init__(self, *args, status: int, text: str):
        self.status = status
        self.text = text
        super().__init__(*args)


class HTTPProvider(ABC):
    """
    Base HTTP Provider with metrics and retry strategy integrated inside.
    """

    PROMETHEUS_HISTOGRAM: Histogram
    HTTP_REQUEST_TIMEOUT: float
    HTTP_REQUEST_RETRY_COUNT: int
    HTTP_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS: float
    HTTP_REQUEST_RETRY_STATUS_FORCELIST = [418, 429, 500, 502, 503, 504]
    # Set by the subclasses that talk to a node. The Keys API and the Alertmanager are not blockchain
    # RPC endpoints, so they stay out of the cross-service RPC metrics.
    RPC_LAYER: str | None = None

    def __init__(self, hosts: list[str]):
        if not hosts:
            raise NoHostsProvided(f"No hosts provided for {self.__class__.__name__}")

        self.hosts = hosts

        self.default_retry_strategy = Retry(
            total=self.HTTP_REQUEST_RETRY_COUNT,
            status_forcelist=self.HTTP_REQUEST_RETRY_STATUS_FORCELIST,
            backoff_factor=self.HTTP_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS,
        )

        # Kept per thread (a Session is not thread-safe) and per retry strategy (it lives on the mounted adapter)
        self._sessions = threading.local()

    @staticmethod
    def _urljoin(host, url):
        if not host.endswith('/'):
            host += '/'
        return urljoin(host, url)

    @staticmethod
    def _retry_key(retry_strategy: Retry) -> Hashable:
        """
        What makes two retry strategies behave the same. Callers build a fresh `Retry` for every call, so the object
        itself cannot be the key; `history` is left out because it is the record of one request, not configuration.
        """

        def hashable(value):
            if isinstance(value, (list, tuple)):
                return tuple(value)
            if isinstance(value, set):
                return frozenset(value)
            return value if isinstance(value, Hashable) else repr(value)

        return tuple(
            sorted((name, hashable(value)) for name, value in vars(retry_strategy).items() if name != 'history')
        )

    def _prepare_session(self, custom_retry_strategy: Retry | None) -> Session:
        """The calling thread's session for this retry strategy, created on first use and reused afterwards"""
        retry_strategy = custom_retry_strategy or self.default_retry_strategy
        sessions: dict[Hashable, Session] | None = getattr(self._sessions, 'by_retry', None)
        if sessions is None:
            sessions = self._sessions.by_retry = {}

        key = self._retry_key(retry_strategy)
        session = sessions.get(key)
        if session is None:
            session = self._new_session(retry_strategy)
            sessions[key] = session
        return session

    @staticmethod
    def _new_session(retry_strategy: Retry) -> Session:
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session = Session()
        session.headers['User-Agent'] = user_agent()
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    @contextmanager
    def _rpc_observation(self, host: str, method: str) -> Iterator[RpcObservation]:
        """Report one round trip in the RPC metrics; an exception leaving the block is the failure."""
        observation = RpcObservation()
        started = time.monotonic()
        result = RESULT_FAIL
        try:
            yield observation
            result = RESULT_SUCCESS
        finally:
            if self.RPC_LAYER is not None:
                observe_rpc_request(
                    layer=self.RPC_LAYER,
                    provider_url=host,
                    method=method,
                    duration=time.monotonic() - started,
                    status=observation.status,
                    result=result,
                )

    def get(
        self,
        endpoint: str,
        path_params: Optional[Sequence[str | int]] = None,
        query_params: Optional[dict] = None,
        force_raise: Callable[..., Exception | None] = lambda _: None,
        force_use_fallback: Callable[..., bool] = lambda _: False,
        timeout: Optional[float | InfinityType] = None,
        retry_strategy: Retry | None = None,
    ) -> tuple[dict | list, dict]:
        """
        Get request with fallbacks
        Returns (data, meta) or raises exception

        force_raise - function that returns an Exception if it should be thrown immediately.
        Sometimes NotOk response from first provider is the response that we are expecting.
        """
        errors: list[Exception] = []

        for index, host in enumerate(self.hosts):
            try:
                result: tuple[dict | list, dict] = self._get_without_fallbacks(
                    host, endpoint, path_params, query_params, timeout, retry_strategy
                )
                if force_use_fallback(result):
                    raise ForceUseFallback(
                        'Forced to use fallback. '
                        f'endpoint: [{endpoint}], '
                        f'path_params: [{path_params}], '
                        f'params: [{query_params}]'
                    )
                return result
            except Exception as e:  # pylint: disable=W0703
                errors.append(e)

                # Check if exception should be raised immediately
                if to_force_raise := force_raise(errors):
                    raise to_force_raise from e

                logger.warning(
                    {
                        'msg': f'[{self.__class__.__name__}] Provider {index + 1} of {len(self.hosts)} '
                        'responded with error',
                        'error': mask_urls_in(str(e)),
                    }
                )

        # Raise error from last provider.
        raise errors[-1]

    def get_stream(
        self,
        endpoint: str,
        path_params: Optional[Sequence[str | int]] = None,
        query_params: Optional[dict] = None,
        force_raise: Callable[..., Exception | None] = lambda _: None,
        timeout: Optional[float | InfinityType] = None,
        retry_strategy: Retry | None = None,
        headers: Optional[dict] = None,
    ) -> Response:
        """
        Get request with fallbacks
        Returns stream
        """
        errors: list[Exception] = []

        for index, host in enumerate(self.hosts):
            try:
                return self._get_stream_without_fallbacks(
                    host, endpoint, path_params, query_params, timeout, retry_strategy, headers
                )
            except Exception as e:  # pylint: disable=W0703
                errors.append(e)

                # Check if exception should be raised immediately
                if to_force_raise := force_raise(errors):
                    raise to_force_raise from e

                logger.warning(
                    {
                        'msg': f'[{self.__class__.__name__}] Provider {index + 1} of {len(self.hosts)} '
                        'responded with error',
                        'error': mask_urls_in(str(e)),
                    }
                )

        # Raise error from last provider.
        raise errors[-1]

    def post(
        self,
        endpoint: str,
        should_parse_json_response: bool = True,
        path_params: Optional[Sequence[str | int]] = None,
        query_body: Optional[dict | list[dict]] = None,
        force_raise: Callable[..., Exception | None] = lambda _: None,
        timeout: Optional[float | InfinityType] = None,
        retry_strategy: Retry | None = None,
    ) -> Tuple[dict | list | str, dict]:
        """
        Post request with fallbacks
        Returns (data, meta) or raises exception

        force_raise - function that returns an Exception if it should be thrown immediately.
        Sometimes NotOk response from first provider is the response that we are expecting.
        """
        errors: list[Exception] = []

        for index, host in enumerate(self.hosts):
            try:
                return self._post_without_fallbacks(
                    host, endpoint, should_parse_json_response, path_params, query_body, timeout, retry_strategy
                )
            except Exception as e:  # pylint: disable=W0703
                errors.append(e)

                # Check if exception should be raised immediately
                if to_force_raise := force_raise(errors):
                    raise to_force_raise from e

                logger.warning(
                    {
                        'msg': f'[{self.__class__.__name__}] Provider {index + 1} of {len(self.hosts)} '
                        'responded with error',
                        'error': mask_urls_in(str(e)),
                    }
                )

        # Raise error from last provider.
        raise errors[-1]

    def _get_stream_without_fallbacks(
        self,
        host: str,
        endpoint: str,
        path_params: Optional[Sequence[str | int]] = None,
        query_params: Optional[dict] = None,
        timeout: Optional[float | InfinityType] = None,
        retry_strategy: Retry | None = None,
        headers: Optional[dict] = None,
    ) -> Response:
        """
        Simple get request without fallbacks
        Returns data stream or raises exception
        """
        complete_endpoint = endpoint.format(*path_params) if path_params else endpoint

        with self.PROMETHEUS_HISTOGRAM.time() as t, self._rpc_observation(host, endpoint) as observed:
            try:
                response = self._prepare_session(retry_strategy).get(
                    self._urljoin(host, complete_endpoint if path_params else endpoint),
                    params=query_params,
                    stream=True,
                    timeout=None if isinstance(timeout, InfinityType) else timeout or self.HTTP_REQUEST_TIMEOUT,
                    headers=headers,
                )
            except Exception as error:
                logger.debug({'msg': mask_urls_in(str(error))})
                t.labels(
                    endpoint=endpoint,
                    code=0,
                    domain=urlparse(host).netloc,
                )
                raise error

            observed.status = response.status_code
            t.labels(
                endpoint=endpoint,
                code=response.status_code,
                domain=urlparse(host).netloc,
            )

            if response.status_code != HTTPStatus.OK:
                response_fail_msg = f'Response from {complete_endpoint} [{response.status_code}] returned.'
                logger.debug({'msg': response_fail_msg})
                raise NotOkResponse(response_fail_msg, status=response.status_code, text=response.text)

        return response

    def _get_without_fallbacks(
        self,
        host: str,
        endpoint: str,
        path_params: Optional[Sequence[str | int]] = None,
        query_params: Optional[dict] = None,
        timeout: Optional[float | InfinityType] = None,
        retry_strategy: Retry | None = None,
    ) -> tuple[dict | list, dict]:
        """
        Simple get request without fallbacks
        Returns (data, meta) or raises exception
        """
        complete_endpoint = endpoint.format(*path_params) if path_params else endpoint

        with self.PROMETHEUS_HISTOGRAM.time() as t, self._rpc_observation(host, endpoint) as observed:
            try:
                response = self._prepare_session(retry_strategy).get(
                    self._urljoin(host, complete_endpoint if path_params else endpoint),
                    params=query_params,
                    timeout=None if isinstance(timeout, InfinityType) else timeout or self.HTTP_REQUEST_TIMEOUT,
                )
            except Exception as error:
                logger.debug({'msg': mask_urls_in(str(error))})
                t.labels(
                    endpoint=endpoint,
                    code=0,
                    domain=urlparse(host).netloc,
                )
                raise error

            observed.status = response.status_code
            t.labels(
                endpoint=endpoint,
                code=response.status_code,
                domain=urlparse(host).netloc,
            )

            if response.status_code != HTTPStatus.OK:
                response_fail_msg = f'Response from {complete_endpoint} [{response.status_code}] returned.'
                logger.debug({'msg': response_fail_msg})
                raise NotOkResponse(response_fail_msg, status=response.status_code, text=response.text)

            try:
                json_response = response.json()
            except Exception as error:
                response_fail_msg = f'Response from {complete_endpoint} [{response.status_code}] returned.'
                logger.debug({'msg': response_fail_msg})
                raise error

        if 'data' in json_response:
            data = json_response['data']
            meta = json_response
        else:
            data = json_response
            meta = {}

        return data, meta

    def _post_without_fallbacks(
        self,
        host: str,
        endpoint: str,
        should_parse_json_response: bool = True,
        path_params: Optional[Sequence[str | int]] = None,
        query_body: Optional[dict | list] = None,
        timeout: Optional[float | InfinityType] = None,
        retry_strategy: Retry | None = None,
    ) -> Tuple[dict | list | str, dict]:
        """
        Simple post request without fallbacks
        Returns (data, meta) or raises exception
        """
        complete_endpoint = endpoint.format(*path_params) if path_params else endpoint

        with self.PROMETHEUS_HISTOGRAM.time() as t, self._rpc_observation(host, endpoint) as observed:
            try:
                # A POST gets a fresh connection, as before sessions were kept. urllib3 does not retry a POST after a
                # read error. A kept connection that the peer closed while it sat idle is noticed before use, but one
                # that is reset on the next packet, silently dropped, or closed just as the request is sent is not,
                # and the request would be lost. POSTs (alerts, validators by ids) are few next to the GETs.
                with self._new_session(retry_strategy or self.default_retry_strategy) as session:
                    response = session.post(
                        self._urljoin(host, complete_endpoint if path_params else endpoint),
                        json=query_body,
                        timeout=None if isinstance(timeout, InfinityType) else timeout or self.HTTP_REQUEST_TIMEOUT,
                    )
            except Exception as error:
                logger.debug({'msg': mask_urls_in(str(error))})
                t.labels(
                    endpoint=endpoint,
                    code=0,
                    domain=urlparse(host).netloc,
                )
                raise error

            observed.status = response.status_code
            t.labels(
                endpoint=endpoint,
                code=response.status_code,
                domain=urlparse(host).netloc,
            )

            if response.status_code != HTTPStatus.OK:
                response_fail_msg = f'Response from {complete_endpoint} [{response.status_code}] returned.'
                logger.debug({'msg': response_fail_msg})
                raise NotOkResponse(response_fail_msg, status=response.status_code, text=response.text)

            if not should_parse_json_response:
                return response.text, {}

            try:
                json_response = response.json()
            except Exception as error:
                response_fail_msg = f'Response from {complete_endpoint} [{response.status_code}] returned.'
                logger.debug({'msg': response_fail_msg})
                raise error

        if 'data' in json_response:
            data = json_response['data']
            del json_response['data']
            meta = json_response
        else:
            data = json_response
            meta = {}

        return data, meta
