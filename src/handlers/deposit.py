import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional, TypeVar

from unsync import unsync
from urllib3 import Retry

from src import variables
from src.alerts.common import CommonAlert
from src.handlers.handler import WatcherHandler
from src.handlers.helpers import slot_description, validator_pubkey_link
from src.keys_source.base_source import NamedKey
from src.metrics.prometheus.duration_meter import duration_meter
from src.providers.consensus.client import ConsensusClient
from src.providers.consensus.typings import (
    DepositRequest,
    FullBlockInfo,
    PendingDeposit,
)
from src.utils.deposit_signature import check_bindings, is_valid_deposit_signature_hex
from src.utils.execution_requests import ExecutionRequestsContext
from src.utils.urls import redact_text
from src.variables import ADDITIONAL_ALERTMANAGER_LABELS

logger = logging.getLogger()

ETH1_ADDRESS_WITHDRAWAL_PREFIX = '0x01'
COMPOUNDING_WITHDRAWAL_PREFIX = '0x02'
WITHDRAWAL_CREDENTIALS_HEX_LENGTH = 66
ADDRESS_PATTERN = re.compile(r'0x[0-9a-f]{40}')


def configured_withdrawal_addresses() -> set[str]:
    addresses = set(variables.VALID_WITHDRAWAL_ADDRESSES)
    if not addresses:
        raise ValueError('The deposit handler needs VALID_WITHDRAWAL_ADDRESSES')
    if malformed := sorted(a for a in addresses if not ADDRESS_PATTERN.fullmatch(a)):
        raise ValueError(f'Malformed addresses in VALID_WITHDRAWAL_ADDRESSES: {", ".join(malformed)}')
    return addresses


def withdrawal_credentials_type(withdrawal_credentials: str, addresses: set[str]) -> Optional[str]:
    """Prefix of `0x01`/`0x02` credentials that pay out to one of `addresses`, None for any other credentials"""
    wc = withdrawal_credentials.lower()
    if len(wc) != WITHDRAWAL_CREDENTIALS_HEX_LENGTH:
        return None
    prefix, padding, address = wc[:4], wc[4:26], '0x' + wc[26:]
    if prefix not in (ETH1_ADDRESS_WITHDRAWAL_PREFIX, COMPOUNDING_WITHDRAWAL_PREFIX) or padding != '00' * 11:
        return None
    return prefix if address in addresses else None


class Violation(Enum):
    # Someone else's credentials took the key first, the deposit tops up their validator
    FRONT_RUN = 'front_run'
    # The key gets no validator from this deposit, so its ETH is burnt
    INVALID_SIGNATURE = 'invalid_signature'
    # The credentials are ours, but not of the type the deposit was made for
    WRONG_WITHDRAWAL_CREDENTIALS_TYPE = 'wrong_withdrawal_credentials_type'


@dataclass
class DepositViolation:
    violation: Violation
    deposit: DepositRequest
    # Credentials the key ended up with and where they were read from; none for a burnt deposit
    effective_withdrawal_credentials: Optional[str] = None
    effective_source: Optional[str] = None


@dataclass
class CheckFailure:
    reason: str
    deposits: list[DepositRequest]


class DepositNotInQueue(Exception):
    pass


class DeadlineExceeded(Exception):
    pass


# Own exceptions: their text has no endpoint in it
_SAFE_ERRORS = (DepositNotInQueue, DeadlineExceeded)


def _reason(what: str, error: Exception) -> str:
    """Line of the alert on a failed check. An exception of an HTTP client can carry an endpoint, so only its type"""
    logger.warning({'msg': f'Deposit check failed: {what}', 'exception': redact_text(str(error))})
    detail = str(error) if isinstance(error, _SAFE_ERRORS) else type(error).__name__
    return f'{what} ({detail})'


# The other handlers of the head wait for this one, and the next head comes in 12 s
HEAD_BUDGET_SECONDS = 8.0
# With less than this left a read is not started
MIN_READ_SECONDS = 0.5
# Per attempt. With both reads done by two attempts, on two nodes or on the only one, it is 7 s at worst.
# Measured on a mainnet head: 0.4 s for 150 keys
REGISTRY_TIMEOUT_SECONDS = 1.5
# Mainnet, December 2026: 3.4k entries, 1.5 MB, read in 0.2 s
QUEUE_TIMEOUT_SECONDS = 2.0


def _retry(consensus: ConsensusClient) -> Retry:
    """One attempt per node, so that a hanging one leaves time for the next; a second one only without a next node"""
    return Retry(
        total=1 if len(consensus.hosts) == 1 else 0,
        backoff_factor=0.5,
        status_forcelist=ConsensusClient.HTTP_REQUEST_RETRY_STATUS_FORCELIST,
    )


# A read that outlives the head deadline is left to finish here: a node that hangs costs the head its deadline, not
# the timeouts of every endpoint. Every read has timeouts of its own, so a left one does not run for long
_READS = ThreadPoolExecutor(max_workers=4, thread_name_prefix='deposit-read')

T = TypeVar('T')


def _before(deadline: float, read: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Result of `read`, or `DeadlineExceeded` when it does not come by `deadline`"""
    remaining = deadline - time.monotonic()
    if remaining < MIN_READ_SECONDS:
        raise DeadlineExceeded(f'no time left of the {HEAD_BUDGET_SECONDS} s budget of the head')
    future = _READS.submit(read, *args, **kwargs)
    try:
        return future.result(timeout=remaining)
    except TimeoutError:
        if future.done():
            # A TimeoutError of the read itself
            raise
        future.cancel()
        raise DeadlineExceeded(f'no answer within the {HEAD_BUDGET_SECONDS} s budget of the head') from None


def _same(entry: PendingDeposit, deposit: DepositRequest) -> bool:
    return (
        entry.pubkey.lower() == deposit.pubkey.lower()
        and entry.withdrawal_credentials.lower() == deposit.withdrawal_credentials.lower()
        and int(entry.amount) == int(deposit.amount)
        and entry.signature.lower() == deposit.signature.lower()
    )


def locate(head: list[DepositRequest], entries: list[PendingDeposit]) -> dict[str, int]:
    """
    Queue positions of the deposits of this head, by deposit index. A request is appended to the queue when it is
    applied, so every deposit of a key without a validator applied at the head is among its last entries, in order.
    """
    start = len(entries) - len(head)
    for offset, deposit in enumerate(head):
        if start + offset < 0 or not _same(entries[start + offset], deposit):
            # The queue is read from the state the deposit was applied to, so it can not miss it
            raise DepositNotInQueue(f'deposit [{deposit.index}] is not in the pending deposits queue')
    return {deposit.index: start + offset for offset, deposit in enumerate(head)}


def compare(deposit: DepositRequest, effective_wc: str, addresses: set[str]) -> Optional[Violation]:
    effective_type = withdrawal_credentials_type(effective_wc, addresses)
    if effective_type is None:
        return Violation.FRONT_RUN
    if effective_type != withdrawal_credentials_type(deposit.withdrawal_credentials, addresses):
        return Violation.WRONG_WITHDRAWAL_CREDENTIALS_TYPE
    return None


def check_queue(
    head: list[DepositRequest],
    deposits: list[DepositRequest],
    entries: list[PendingDeposit],
    addresses: set[str],
    genesis_fork_version: bytes,
) -> list[DepositViolation]:
    """
    Replays the queue of a key that has no validator yet the way `apply_pending_deposit` will. `head` is every deposit
    of the key applied at this head, whatever its credentials, and `deposits` are the ones of them to check.
    """
    positions = locate(head, entries)
    first_valid = next(
        (
            position
            for position, entry in enumerate(entries)
            if is_valid_deposit_signature_hex(
                entry.pubkey, entry.withdrawal_credentials, entry.amount, entry.signature, genesis_fork_version
            )
        ),
        None,
    )

    violations = []
    for deposit in deposits:
        if first_valid is None or first_valid > positions[deposit.index]:
            # Nothing before it creates the validator and it can not either, so it is dropped
            violations.append(DepositViolation(Violation.INVALID_SIGNATURE, deposit))
            continue
        wc = entries[first_valid].withdrawal_credentials
        if violation := compare(deposit, wc, addresses):
            violations.append(DepositViolation(violation, deposit, wc, 'pending deposits queue'))
    return violations


@dataclass
class _Report:
    violations: list[DepositViolation] = field(default_factory=list)
    failures: list[CheckFailure] = field(default_factory=list)
    # Deposits with a verdict or a failure that ends their check
    finished: set[str] = field(default_factory=set)

    def finish(self, deposits: list[DepositRequest]):
        self.finished.update(d.index for d in deposits)

    def fail(self, what: str, error: Exception, deposits: list[DepositRequest]):
        if deposits := [d for d in deposits if d.index not in self.finished]:
            self.failures.append(CheckFailure(_reason(what, error), deposits))
            self.finish(deposits)


class DepositHandler(WatcherHandler):
    """
    Checks that every deposit to our withdrawal credentials ends up on a validator with them.

    The consensus layer takes the credentials of a validator from the first deposit of its key with a valid
    signature, and turns every later deposit into a top-up. So the history of a key is read from the state the
    deposit was applied to: the validator registry, and the pending deposits queue for a key not registered yet.

    A check that can not be completed is reported with `HeadWatcherDepositCheckFailed`; only a failed alert delivery
    leaves `handle`, so that the head is retried.
    """

    def __init__(self):
        super().__init__()
        # At startup rather than at the first deposit to a new key, hours later
        check_bindings()
        self._addresses = configured_withdrawal_addresses()
        # A typo here means that no deposit is ever checked
        logger.info({"msg": f"Deposits are checked against withdrawal addresses {sorted(self._addresses)}"})

    @unsync
    @duration_meter()
    def handle(self, watcher, head: FullBlockInfo):
        ctx = watcher.execution_requests(head)
        if not ctx.deposits:
            logger.debug({"msg": f"No deposit requests applied at block [{head.message.slot}]"})
            return
        deadline = time.monotonic() + HEAD_BUDGET_SECONDS

        deposits = [
            d
            for d in ctx.deposits
            if withdrawal_credentials_type(d.withdrawal_credentials, self._addresses) is not None
        ]
        if not deposits:
            logger.debug({"msg": f"No deposits to our credentials applied at block [{head.message.slot}]"})
            return

        report = _Report()
        try:
            self._check(watcher, ctx, deposits, self._addresses, deadline, report)
        except Exception as e:  # pylint: disable=broad-except
            report.fail('deposits were not checked', e, deposits)

        for violation in Violation:
            if found := [v for v in report.violations if v.violation == violation]:
                self._send_alert(watcher, ctx, violation, found)
        if report.failures:
            self._send_check_failed_alert(watcher, ctx, report.failures)

    @staticmethod
    def _check(
        watcher,
        ctx: ExecutionRequestsContext,
        deposits: list[DepositRequest],
        addresses: set[str],
        deadline: float,
        report: _Report,
    ):
        by_pubkey: dict[str, list[DepositRequest]] = {}
        for deposit in sorted(deposits, key=lambda d: int(d.index)):
            by_pubkey.setdefault(deposit.pubkey.lower(), []).append(deposit)

        try:
            registered = _before(deadline, DepositHandler._read_registry, watcher, ctx, list(by_pubkey))
        except Exception as e:  # pylint: disable=broad-except
            report.fail('validator registry was not read', e, deposits)
            return

        for pubkey, wc in registered.items():
            for deposit in by_pubkey.get(pubkey, []):
                if violation := compare(deposit, wc, addresses):
                    report.violations.append(DepositViolation(violation, deposit, wc, 'validator registry'))
                report.finish([deposit])

        unregistered = [pubkey for pubkey in by_pubkey if pubkey not in registered]
        if not unregistered:
            return
        try:
            queue = _before(
                deadline,
                watcher.consensus.get_pending_deposits,
                ctx.state_root,
                set(unregistered),
                timeout=QUEUE_TIMEOUT_SECONDS,
                retry_strategy=_retry(watcher.consensus),
            )
        except Exception as e:  # pylint: disable=broad-except
            report.fail('pending deposits queue was not read', e, [d for p in unregistered for d in by_pubkey[p]])
            return

        # Every deposit of the key at this head, including the ones not checked: they take their places in the queue
        head: dict[str, list[DepositRequest]] = {}
        for deposit in sorted(ctx.deposits, key=lambda d: int(d.index)):
            head.setdefault(deposit.pubkey.lower(), []).append(deposit)
        for pubkey in unregistered:
            entries = [e for e in queue if e.pubkey.lower() == pubkey]
            try:
                report.violations.extend(
                    check_queue(head[pubkey], by_pubkey[pubkey], entries, addresses, watcher.genesis_fork_version)
                )
                report.finish(by_pubkey[pubkey])
            except DepositNotInQueue as e:
                report.fail('pending deposits queue does not match the block', e, by_pubkey[pubkey])
            except Exception as e:  # pylint: disable=broad-except
                report.fail('pending deposits queue was not replayed', e, by_pubkey[pubkey])

    @staticmethod
    def _read_registry(watcher, ctx: ExecutionRequestsContext, pubkeys: list[str]) -> dict[str, str]:
        """Credentials of the registered keys"""
        # POST: a batch of deposits can carry a hundred keys and more, too long for the query of a GET
        validators = watcher.consensus.post_validators_by_ids(
            ctx.state_root, pubkeys, timeout=REGISTRY_TIMEOUT_SECONDS, retry_strategy=_retry(watcher.consensus)
        )
        if len(validators) > len(pubkeys):
            raise ValueError(f'{len(validators)} validators returned for {len(pubkeys)} keys')
        return {v.validator.pubkey.lower(): v.validator.withdrawal_credentials for v in validators}

    def _send_alert(
        self,
        watcher,
        ctx: ExecutionRequestsContext,
        violation: Violation,
        violations: list[DepositViolation],
    ):
        if violation == Violation.FRONT_RUN:
            alert = CommonAlert(name="HeadWatcherDepositFrontRun", severity="critical")
            summary = "**🚨🚨🚨 Deposit to our withdrawal credentials was front-run: the validator has foreign withdrawal credentials**"
        elif violation == Violation.INVALID_SIGNATURE:
            alert = CommonAlert(name="HeadWatcherDepositInvalidSignature", severity="critical")
            summary = "**🚨🚨🚨 Deposit to our withdrawal credentials has an invalid signature and no valid deposit of the key before it: the ETH is lost**"
        else:
            alert = CommonAlert(name="HeadWatcherDepositWrongWithdrawalCredentialsType", severity="high")
            summary = (
                "**⚠️⚠️⚠️ Deposit to our withdrawal credentials went to a validator with our credentials of another type**"
            )

        description = '\n\n'.join(self._describe(v, watcher.user_keys) for v in violations)
        description += f'\n\n{slot_description(ctx)}'
        self.send_alert(watcher, alert.build_body(summary, description, ADDITIONAL_ALERTMANAGER_LABELS))

    def _send_check_failed_alert(self, watcher, ctx: ExecutionRequestsContext, failures: list[CheckFailure]):
        alert = CommonAlert(name="HeadWatcherDepositCheckFailed", severity="high")
        summary = "**⚠️ Deposits to our withdrawal credentials were not checked, check them by hand**"
        description = '\n\n'.join(
            f'- {failure.reason}\n'
            + '\n'.join(f'Pubkey: {d.pubkey}, deposit index: {d.index}' for d in failure.deposits)
            for failure in failures
        )
        description += f'\n\n{slot_description(ctx)}'
        self.send_alert(watcher, alert.build_body(summary, description, ADDITIONAL_ALERTMANAGER_LABELS))

    @staticmethod
    def _describe(violation: DepositViolation, keys: dict[str, NamedKey]) -> str:
        deposit = violation.deposit
        lines = [f'- Pubkey: {validator_pubkey_link(deposit.pubkey, keys)}']
        if key := keys.get(deposit.pubkey):
            lines.append(f'Module: {key.moduleIndex}, operator: {key.operatorName} ({key.operatorIndex})')
        lines.append(f'Deposit withdrawal credentials: {deposit.withdrawal_credentials}')
        if violation.effective_withdrawal_credentials:
            lines.append(
                f'Validator withdrawal credentials: {violation.effective_withdrawal_credentials} '
                f'(from the {violation.effective_source})'
            )
        lines.append(f'Amount (gwei): {deposit.amount}')
        lines.append(f'Deposit index: {deposit.index}')
        return '\n'.join(lines)
