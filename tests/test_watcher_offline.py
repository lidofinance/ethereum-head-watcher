"""The watcher's decisions against a fake consensus node, no network; exact alert text stays in test_watcher.py.
Keys come from a file (`KEYS_SOURCE=file`), which takes the execution layer out of the picture too."""

import logging
import time
from types import SimpleNamespace

import pytest
import yaml

from src import variables
from src import watcher as watcher_module
from src.handlers.exit import ExitsHandler
from src.handlers.fork import ForkHandler
from src.handlers.slashing import SlashingHandler
from src.keys_source.file_source import FileSource
from src.watcher import Watcher
from tests.node_fake import BeaconNodeFake, attester_slashing, current_slot, voluntary_exit

OUR_KEY = '0x' + 'a1' * 48
OUR_OTHER_KEY = '0x' + 'a2' * 48
FOREIGN_KEY = '0x' + 'ff' * 48

# index -> pubkey, the mapping the watcher builds from the validators endpoint.
VALIDATORS = {'100': OUR_KEY, '101': OUR_OTHER_KEY, '900': FOREIGN_KEY}


@pytest.fixture
def keys_file(tmp_path, monkeypatch):
    """Two of the three validators above are ours, under two operators of one module."""
    path = tmp_path / 'keys.yml'
    path.write_text(
        yaml.safe_dump(
            {
                'operators': [
                    {'name': 'Operator One', 'keys': [OUR_KEY]},
                    {'name': 'Operator Two', 'keys': [OUR_OTHER_KEY]},
                ]
            }
        )
    )
    monkeypatch.setattr(variables, 'KEYS_FILE_PATH', str(path))
    return path


@pytest.fixture
def dry_run(monkeypatch):
    """Alerts are asserted from the log, as in the integration tests. Nothing is posted anywhere."""
    monkeypatch.setattr(variables, 'DRY_RUN', True)


def build_watcher(node, monkeypatch) -> Watcher:
    monkeypatch.setattr(variables, 'CONSENSUS_CLIENT_URI', [node.url])
    monkeypatch.setattr(variables, 'ALERTMANAGER_URI', [node.url])
    # No web3: the exits handler only reaches for the execution layer when an exit is one of ours,
    # and the cases below that involve our keys are slashings.
    return Watcher([ForkHandler(), SlashingHandler(), ExitsHandler()], FileSource(), None)


def test_a_slot_range_is_processed(keys_file, dry_run, monkeypatch):
    start = current_slot() - 3
    node = BeaconNodeFake(head_slot=start, validators=VALIDATORS).start()
    try:
        watcher = build_watcher(node, monkeypatch)

        watcher.run(f'{start}-{start + 2}')

        assert [h.header.message.slot for h in watcher.handled_blocks] == [str(s) for s in range(start, start + 3)]
        assert watcher.keys_updater.done()
        assert watcher.validators_updater.done()
        assert set(watcher.user_keys) == {OUR_KEY, OUR_OTHER_KEY}
        assert watcher.indexed_validators_keys == VALIDATORS
    finally:
        node.stop()


def test_a_slashing_of_our_validator_alerts_and_names_the_operator(caplog, keys_file, dry_run, monkeypatch):
    slot = current_slot() - 2
    node = BeaconNodeFake(
        head_slot=slot,
        validators=VALIDATORS,
        bodies={slot + 1: {'attester_slashings': [attester_slashing(['100'])]}},
    ).start()
    try:
        caplog.set_level(logging.INFO)
        watcher = build_watcher(node, monkeypatch)

        watcher.run(f'{slot}-{slot + 1}')

        assert 'Our validators were slashed' in caplog.text
        assert 'Operator One' in caplog.text
    finally:
        node.stop()


def test_a_slashing_of_a_foreign_validator_is_not_a_user_alert(caplog, keys_file, dry_run, monkeypatch):
    slot = current_slot() - 2
    node = BeaconNodeFake(
        head_slot=slot,
        validators=VALIDATORS,
        bodies={slot + 1: {'attester_slashings': [attester_slashing(['900'])]}},
    ).start()
    try:
        caplog.set_level(logging.INFO)
        watcher = build_watcher(node, monkeypatch)

        watcher.run(f'{slot}-{slot + 1}')

        # The watcher still reports it — somebody was slashed — but not as ours, which is the
        # distinction that decides who gets paged.
        assert 'Our validators were slashed' not in caplog.text
        assert 'slashed' in caplog.text
    finally:
        node.stop()


def test_an_exit_of_a_validator_we_do_not_know_is_not_a_user_alert(caplog, keys_file, dry_run, monkeypatch):
    slot = current_slot() - 2
    node = BeaconNodeFake(
        head_slot=slot,
        validators=VALIDATORS,
        bodies={slot + 1: {'voluntary_exits': [voluntary_exit('900')]}},
    ).start()
    try:
        caplog.set_level(logging.INFO)
        watcher = build_watcher(node, monkeypatch)

        watcher.run(f'{slot}-{slot + 1}')

        assert 'Our validators were unexpectedly exited' not in caplog.text
    finally:
        node.stop()


def test_the_reorg_alert_fires_for_an_unknown_parent(caplog, keys_file, dry_run, monkeypatch):
    # The fork handler's other half: a head whose parent was never handled means the chain moved
    # under the watcher, and this is the one alert that needs no keys at all.
    start = current_slot() - 5
    node = BeaconNodeFake(head_slot=start, validators=VALIDATORS).start()
    try:
        caplog.set_level(logging.INFO)
        watcher = build_watcher(node, monkeypatch)

        watcher.run(f'{start}-{start + 1}')
        caplog.clear()
        # Skip a slot: the next head's parent_root is a root the watcher has not seen.
        watcher.run(f'{start + 3}-{start + 3}')

        assert 'unhandled' in caplog.text.lower() or 'reorg' in caplog.text.lower()
    finally:
        node.stop()


def test_a_head_waits_for_the_validator_index_and_is_handled_once_it_loads(caplog, keys_file, dry_run, monkeypatch):
    # An empty index is what a failed load leaves behind. Handled then, the head would lose the slashing of our
    # validator, and its pulse would open readiness.
    slot = current_slot() - 2
    node = BeaconNodeFake(
        head_slot=slot, validators={}, bodies={slot: {'attester_slashings': [attester_slashing(['100'])]}}
    ).start()
    pulses = []
    monkeypatch.setattr(watcher_module, 'pulse', lambda: pulses.append(slot))
    try:
        caplog.set_level(logging.INFO)
        watcher = build_watcher(node, monkeypatch)

        assert watcher.run_cycle(str(slot)) is False
        assert not watcher.handled_blocks
        assert not pulses

        node.validators = VALIDATORS
        assert watcher.run_cycle(str(slot)) is True
        assert pulses == [slot]
        assert 'Our validators were slashed' in caplog.text
    finally:
        node.stop()


def test_the_validator_index_is_read_once_per_epoch_boundary(keys_file, monkeypatch):
    # While a head waits for the keys, the cycle runs every second and reschedules the updaters
    node = BeaconNodeFake(validators=VALIDATORS).start()
    try:
        watcher = build_watcher(node, monkeypatch)
        boundary = watcher.genesis_time + (current_slot() // 32 + 1) * 32 * 12
        monkeypatch.setattr(watcher_module, 'time', SimpleNamespace(time=lambda: boundary + 1, sleep=time.sleep))

        for _ in range(3):
            watcher._update_validators().result()  # pylint: disable=protected-access

        assert node.requests['states/{state}/validators'] == 1
    finally:
        node.stop()


# --- the incremental validator index refresh ---------------------------------------------------------------
# A contiguous registry, which is what the incremental refresh needs: it walks indexes, so a hole below the
# highest known index would never be filled by a windowed fetch.
CONTIGUOUS = {str(i): '0x' + f'{i + 1:02x}' * 48 for i in range(4)}


class Clock:
    """A clock a test moves by hand, in place of `time` inside the watcher module."""

    def __init__(self, now: float):
        self.now = now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds):
        time.sleep(seconds)


@pytest.fixture
def at_epoch_boundary(monkeypatch):
    """Freeze the watcher on the first slot of an epoch, where `_update_validators` does its work."""

    def install(watcher) -> Clock:
        epoch = current_slot() // 32 + 1
        clock = Clock(watcher.genesis_time + epoch * 32 * 12 + 1)
        monkeypatch.setattr(watcher_module, 'time', clock)
        return clock

    return install


def next_epoch(clock: Clock) -> None:
    clock.now += 32 * 12


def test_the_first_refresh_is_a_full_scan_and_the_next_one_only_walks_the_tail(
    keys_file, monkeypatch, at_epoch_boundary
):
    # Nothing is known yet, so the first refresh has to stream the whole registry; from then on the registry is
    # append-only, and a window starting a tail below the highest known index is enough.
    node = BeaconNodeFake(validators=dict(CONTIGUOUS)).start()
    try:
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_INCREMENTAL', True)
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_CHUNK_SIZE', 4)
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_REFETCH_TAIL', 2)
        watcher = build_watcher(node, monkeypatch)
        clock = at_epoch_boundary(watcher)

        watcher._update_validators().result()  # pylint: disable=protected-access
        assert watcher.indexed_validators_keys == CONTIGUOUS
        assert node.requests['states/{state}/validators'] == 1
        assert node.requests['POST states/{state}/validators'] == 0

        # A validator activated since the last refresh is picked up by the window
        newcomer = {'4': '0x' + 'b1' * 48}
        node.validators.update(newcomer)
        next_epoch(clock)
        watcher._update_validators().result()  # pylint: disable=protected-access

        assert watcher.indexed_validators_keys == {**CONTIGUOUS, **newcomer}
        # The whole registry was never streamed again
        assert node.requests['states/{state}/validators'] == 1
        # Tail of 2 below index 4, so the window opens at 2 and stops on the first short page
        assert node.validator_id_batches == [['2', '3', '4', '5']]
    finally:
        node.stop()


def test_the_incremental_refresh_is_read_once_per_epoch_boundary(keys_file, monkeypatch, at_epoch_boundary):
    # While a head waits for the keys, the cycle runs every second and reschedules the updaters. The guard that
    # holds for the full scan has to hold for the incremental one too, or every retry is another round of POSTs.
    node = BeaconNodeFake(validators=dict(CONTIGUOUS)).start()
    try:
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_INCREMENTAL', True)
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_CHUNK_SIZE', 8)
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_REFETCH_TAIL', 2)
        watcher = build_watcher(node, monkeypatch)
        clock = at_epoch_boundary(watcher)

        watcher._update_validators().result()  # pylint: disable=protected-access
        next_epoch(clock)
        for _ in range(3):
            watcher._update_validators().result()  # pylint: disable=protected-access

        assert node.requests['states/{state}/validators'] == 1
        assert node.requests['POST states/{state}/validators'] == 1
    finally:
        node.stop()


def test_a_node_that_ignores_the_id_filter_falls_back_to_a_full_scan(caplog, keys_file, monkeypatch, at_epoch_boundary):
    # Answering a windowed request with the whole registry would otherwise look like an endless run of full pages,
    # and the watcher would walk the registry until it hit the request cap.
    node = BeaconNodeFake(validators=dict(CONTIGUOUS)).start()
    try:
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_INCREMENTAL', True)
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_CHUNK_SIZE', 2)
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_REFETCH_TAIL', 1)
        watcher = build_watcher(node, monkeypatch)
        clock = at_epoch_boundary(watcher)

        watcher._update_validators().result()  # pylint: disable=protected-access
        caplog.set_level(logging.INFO)
        node.ignore_validator_id_filter = True
        next_epoch(clock)
        watcher._update_validators().result()  # pylint: disable=protected-access

        assert 'node is ignoring the id filter' in caplog.text
        assert node.requests['states/{state}/validators'] == 2  # the fallback streamed the registry again
        assert watcher.indexed_validators_keys == CONTIGUOUS
    finally:
        node.stop()


def test_an_index_with_holes_falls_back_to_a_full_scan(keys_file, monkeypatch, at_epoch_boundary):
    # VALIDATORS is 100, 101 and 900: a window walking up from the highest known index would never fill the gaps
    # an interrupted scan left behind.
    node = BeaconNodeFake(validators=dict(VALIDATORS)).start()
    try:
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_INCREMENTAL', True)
        watcher = build_watcher(node, monkeypatch)
        clock = at_epoch_boundary(watcher)

        watcher._update_validators().result()  # pylint: disable=protected-access
        next_epoch(clock)
        watcher._update_validators().result()  # pylint: disable=protected-access

        assert node.requests['POST states/{state}/validators'] == 0
        assert node.requests['states/{state}/validators'] == 2
        assert watcher.indexed_validators_keys == VALIDATORS
    finally:
        node.stop()


def test_the_incremental_refresh_can_be_turned_off(keys_file, monkeypatch, at_epoch_boundary):
    node = BeaconNodeFake(validators=dict(CONTIGUOUS)).start()
    try:
        monkeypatch.setattr(variables, 'VALIDATORS_INDEX_INCREMENTAL', False)
        watcher = build_watcher(node, monkeypatch)
        clock = at_epoch_boundary(watcher)

        watcher._update_validators().result()  # pylint: disable=protected-access
        next_epoch(clock)
        watcher._update_validators().result()  # pylint: disable=protected-access

        assert node.requests['POST states/{state}/validators'] == 0
        assert node.requests['states/{state}/validators'] == 2
    finally:
        node.stop()
