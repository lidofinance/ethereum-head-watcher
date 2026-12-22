"""A provider keeps its sessions, so requests share kept-alive connections instead of a DNS lookup and a connect each."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import json_stream
import json_stream.tokenizer
import pytest
from urllib3 import Retry

from src.providers.http_provider import streamed_json
from src.providers.keys_api.client import KeysAPIClient


class KeepAliveNode:
    """
    An HTTP/1.1 server that counts the TCP connections it accepted. `/flaky` fails `flaky_failures` times first.
    With `drops_reused_connections` a POST that is not the first request on its connection gets no answer: the
    connection is closed instead, as a load balancer does with one it has already forgotten.
    """

    def __init__(self, flaky_failures: int = 0, drops_reused_connections: bool = False):
        self.connections = 0
        self.drops_reused_connections = drops_reused_connections
        self.flaky_failures = flaky_failures
        self._lock = threading.Lock()
        node = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def setup(self):
                super().setup()
                self.served = 0
                with node._lock:  # pylint: disable=protected-access
                    node.connections += 1

            def do_GET(self):  # pylint: disable=invalid-name
                if self.path.startswith('/chunked'):
                    self._send_chunked()
                    return
                if self.path == '/flaky':
                    with node._lock:  # pylint: disable=protected-access
                        fail = node.flaky_failures > 0
                        node.flaky_failures -= 1
                    if fail:
                        self._send(503, {'error': 'busy'})
                        return
                self._send(200, {'data': {'path': self.path}})

            def do_POST(self):  # pylint: disable=invalid-name
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                if node.drops_reused_connections and self.served:
                    self.close_connection = True  # pylint: disable=attribute-defined-outside-init
                    return
                self._send(200, {'data': {'path': self.path}})

            def _send(self, status: int, payload: dict):
                self.served += 1
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_chunked(self):
                # As a beacon node sends a big list: chunked, with keys after `data`, and the tail in a chunk of its
                # own, so a parser that stops after `data` has not read it
                size = int(self.path.partition('?n=')[2] or 500)
                body = json.dumps({'data': [{'index': str(i)} for i in range(size)], 'finalized': False}).encode()
                cut = body.index(b']') + 1
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                try:
                    for part in (body[:cut], body[cut:]):
                        self.wfile.write(b'%x\r\n%s\r\n' % (len(part), part))
                        self.wfile.flush()
                    self.wfile.write(b'0\r\n\r\n')
                except ConnectionError:
                    pass  # the client dropped the stream on purpose

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def node():
    fake = KeepAliveNode()
    yield fake
    fake.stop()


def test_a_second_request_reuses_the_session_and_its_connection(node):
    client = KeysAPIClient([node.url])

    first_session = client._prepare_session(None)  # pylint: disable=protected-access
    client.get('v1/status')
    client.get('v1/status')

    assert client._prepare_session(None) is first_session  # pylint: disable=protected-access
    assert node.connections == 1


def test_equal_retry_strategies_share_a_session_and_different_ones_do_not(node):
    client = KeysAPIClient([node.url])

    # ConsensusClient builds a fresh Retry for every call, so equal configuration has to map to one session
    one = client._prepare_session(Retry(total=1, backoff_factor=0.5, status_forcelist=[503]))  # pylint: disable=W0212
    same = client._prepare_session(Retry(total=1, backoff_factor=0.5, status_forcelist=[503]))  # pylint: disable=W0212
    other = client._prepare_session(Retry(total=0))  # pylint: disable=protected-access
    default = client._prepare_session(None)  # pylint: disable=protected-access

    assert one is same
    assert len({id(one), id(other), id(default)}) == 3
    assert one.get_adapter(node.url).max_retries.total == 1
    assert other.get_adapter(node.url).max_retries.total == 0


def test_every_thread_has_its_own_session(node):
    client = KeysAPIClient([node.url])

    with ThreadPoolExecutor(max_workers=2) as pool:
        barrier = threading.Barrier(2)

        def session_of_this_thread():
            barrier.wait()
            return client._prepare_session(None)  # pylint: disable=protected-access

        # The sessions themselves are kept, not their ids: once a worker exits its session is freed, and a new
        # object could get the same id
        sessions = list(pool.map(lambda _: session_of_this_thread(), range(2)))

    assert sessions[0] is not sessions[1]
    main_session = client._prepare_session(None)  # pylint: disable=protected-access
    assert all(main_session is not session for session in sessions)


@pytest.fixture(params=['default', 'python'])
def tokenizer(request, monkeypatch):
    """The Rust tokenizer reads ahead and often reaches the end by luck; the pure Python one stops right after `data`"""
    if request.param == 'python':
        load = json_stream.load
        monkeypatch.setattr(json_stream, 'load', lambda chunks: load(chunks, tokenizer=json_stream.tokenizer.tokenize))
    return request.param


def test_a_parsed_stream_gives_its_connection_back(node, tokenizer):  # pylint: disable=unused-argument
    client = KeysAPIClient([node.url])

    for _ in range(3):
        with streamed_json(client.get_stream('chunked')) as body:
            assert [item['index'] for item in body['data']] == [str(i) for i in range(500)]

    assert node.connections == 1


def test_an_open_stream_does_not_block_other_requests(node):
    client = KeysAPIClient([node.url])

    with streamed_json(client.get_stream('chunked')) as body:
        # The stream is not read yet, so it holds its connection; this request must get another one, not wait
        data, _ = client.get('v1/status', timeout=2)
        assert data == {'path': '/v1/status'}
        assert len(list(body['data'])) == 500
    connections_before = node.connections
    client.get('v1/status')
    with streamed_json(client.get_stream('chunked')) as body:
        assert len(list(body['data'])) == 500

    assert node.connections == connections_before


def test_a_tail_over_the_limit_is_not_read_and_its_socket_is_dropped(node):
    client = KeysAPIClient([node.url])

    for _ in range(2):
        with streamed_json(client.get_stream('chunked?n=50000')) as body:
            assert body['data'][0]['index'] == '0'

    assert node.connections == 2


def test_a_post_does_not_ride_a_kept_connection():
    node = KeepAliveNode(drops_reused_connections=True)
    try:
        client = KeysAPIClient([node.url])
        client.get('v1/status')  # leaves a kept connection that a POST must not use: it would not be retried

        data, _ = client.post('v1/alerts', query_body=[{'labels': {'alertname': 'test'}}])

        assert data == {'path': '/v1/alerts'}
        assert node.connections == 2
    finally:
        node.stop()


def test_retries_and_fallback_behave_as_before():
    flaky = KeepAliveNode(flaky_failures=1)
    down = KeepAliveNode(flaky_failures=10)
    healthy = KeepAliveNode()
    try:
        # One 503 is retried on the same host
        data, _ = KeysAPIClient([flaky.url]).get('flaky', retry_strategy=Retry(total=1, status_forcelist=[503]))
        assert data == {'path': '/flaky'}

        # A host that keeps failing is given up on and the next one answers
        client = KeysAPIClient([down.url, healthy.url])
        data, _ = client.get('flaky', retry_strategy=Retry(total=1, status_forcelist=[503]))
        assert data == {'path': '/flaky'}
        assert down.flaky_failures == 8  # the first try and one retry
        client.get('flaky', retry_strategy=Retry(total=1, status_forcelist=[503]))
        assert healthy.connections == 1
    finally:
        for node in (flaky, down, healthy):
            node.stop()
