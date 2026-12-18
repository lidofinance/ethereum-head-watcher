import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from unsync import unsync
from urllib3 import Retry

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
from src.utils.deposit_origin import DepositOriginUnknown, deposits_made_by_lido
from src.utils.deposit_signature import is_valid_deposit_signature_hex
from src.utils.execution_requests import ExecutionRequestsContext
from src.utils.urls import redact_text
from src.variables import ADDITIONAL_ALERTMANAGER_LABELS

logger = logging.getLogger()

ETH1_ADDRESS_WITHDRAWAL_PREFIX = '0x01'
COMPOUNDING_WITHDRAWAL_PREFIX = '0x02'
WITHDRAWAL_CREDENTIALS_HEX_LENGTH = 66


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


def _reason(what: str, error: Exception) -> str:
    """Line of the alert on a failed check. An exception of an HTTP client can carry an endpoint, so only its type"""
    logger.warning({'msg': f'Deposit check failed: {what}', 'exception': redact_text(str(error))})
    detail = str(error) if isinstance(error, (DepositOriginUnknown, DepositNotInQueue)) else type(error).__name__
    return f'{what} ({detail})'


# The EL node may not have the block yet: 1 of 40 mainnet heads at 1.7 s into the slot, getLogs itself takes 0.1-0.2 s
ORIGIN_ATTEMPTS = 2
ORIGIN_RETRY_DELAY_SECONDS = 1.0
# Measured on a mainnet head: 0.4 s for 150 keys
REGISTRY_TIMEOUT_SECONDS = 5.0
REGISTRY_RETRY = Retry(
    total=1, backoff_factor=0.5, status_forcelist=ConsensusClient.HTTP_REQUEST_RETRY_STATUS_FORCELIST
)


class DepositHandler(WatcherHandler):
    """
    Checks that every deposit Lido makes to our withdrawal credentials ends up on a validator with them.

    The consensus layer takes the credentials of a validator from the first deposit of its key with a valid
    signature, and turns every later deposit into a top-up. So the history of a key is read from the state the
    deposit was applied to: the validator registry, and the pending deposits queue for a key not registered yet.
    """

    def __init__(self):
        super().__init__()
        self._no_addresses_reported = False

    @unsync
    @duration_meter()
    def handle(self, watcher, head: FullBlockInfo):
        ctx = watcher.execution_requests(head)
        if not ctx.deposits:
            logger.debug({"msg": f"No deposit requests applied at block [{head.message.slot}]"})
            return

        try:
            addresses = watcher.valid_withdrawal_addresses
        except Exception as e:  # pylint: disable=broad-except
            logger.error(
                {
                    "msg": "Can not read the withdrawal addresses, deposits are not checked",
                    "exception": redact_text(str(e)),
                }
            )
            return
        if not addresses:
            if not self._no_addresses_reported:
                logger.warning({"msg": "No withdrawal addresses to check deposits against, deposits are not checked"})
                self._no_addresses_reported = True
            return

        deposits = [
            d for d in ctx.deposits if withdrawal_credentials_type(d.withdrawal_credentials, addresses) is not None
        ]
        if not deposits:
            logger.debug({"msg": f"No deposits to our credentials applied at block [{head.message.slot}]"})
            return

        failures: list[CheckFailure] = []
        deposits, made_by_lido = self._made_by_lido(watcher, ctx, deposits, failures)
        if deposits:
            self._check(watcher, ctx, deposits, made_by_lido, failures)
        if failures:
            self._send_check_failed_alert(watcher, ctx, failures)

    @staticmethod
    def _made_by_lido(
        watcher, ctx: ExecutionRequestsContext, deposits: list[DepositRequest], failures: list[CheckFailure]
    ) -> tuple[list[DepositRequest], str]:
        """Deposits left to check and the line of the alerts that tells whether they are Lido's"""
        for attempt in range(ORIGIN_ATTEMPTS):
            try:
                sources = watcher.deposit_log_sources
                if sources is None:
                    return deposits, 'not checked, no execution layer'
                lido = deposits_made_by_lido(watcher.execution, sources, ctx.el_block_hash, deposits)
                break
            except Exception as e:  # pylint: disable=broad-except
                if attempt + 1 < ORIGIN_ATTEMPTS:
                    time.sleep(ORIGIN_RETRY_DELAY_SECONDS)
                    continue
                # Checked as Lido's: an alert on someone else's deposit is better than a missed one on ours
                failures.append(CheckFailure(_reason('deposit transactions were not read', e), deposits))
                return deposits, 'unknown, deposit transactions were not read'

        if others := [d for d in deposits if d not in lido]:
            logger.info(
                {
                    'msg': f'Deposits to our credentials not made by Lido applied at block [{ctx.state_slot}]',
                    'deposits': [d.index for d in others],
                }
            )
        return lido, 'yes'

    def _check(
        self,
        watcher,
        ctx: ExecutionRequestsContext,
        deposits: list[DepositRequest],
        made_by_lido: str,
        failures: list[CheckFailure],
    ):
        by_pubkey: dict[str, list[DepositRequest]] = {}
        for deposit in sorted(deposits, key=lambda d: int(d.index)):
            by_pubkey.setdefault(deposit.pubkey.lower(), []).append(deposit)

        try:
            registered = self._read_registry(watcher, ctx, list(by_pubkey))
        except Exception as e:  # pylint: disable=broad-except
            failures.append(CheckFailure(_reason('validator registry was not read', e), deposits))
            return

        violations = []
        for pubkey, wc in registered.items():
            for deposit in by_pubkey.get(pubkey, []):
                if violation := self._compare(deposit, wc, watcher.valid_withdrawal_addresses):
                    violations.append(DepositViolation(violation, deposit, wc, 'validator registry'))
        # Sent before the queue is read, so that a failed read does not take them along
        self._send_alerts(watcher, ctx, violations, made_by_lido)

        unregistered = [pubkey for pubkey in by_pubkey if pubkey not in registered]
        if not unregistered:
            return
        try:
            queue = watcher.consensus.get_pending_deposits(ctx.state_root, set(unregistered))
        except Exception as e:  # pylint: disable=broad-except
            failures.append(
                CheckFailure(
                    _reason('pending deposits queue was not read', e),
                    [d for pubkey in unregistered for d in by_pubkey[pubkey]],
                )
            )
            return

        violations = []
        for pubkey in unregistered:
            entries = [e for e in queue if e.pubkey.lower() == pubkey]
            try:
                violations.extend(self._check_queue(watcher, by_pubkey[pubkey], entries))
            except DepositNotInQueue as e:
                failures.append(
                    CheckFailure(_reason('pending deposits queue does not match the block', e), by_pubkey[pubkey])
                )
        self._send_alerts(watcher, ctx, violations, made_by_lido)

    @staticmethod
    def _read_registry(watcher, ctx: ExecutionRequestsContext, pubkeys: list[str]) -> dict[str, str]:
        """Credentials of the registered keys"""
        # POST: a batch of deposits can carry a hundred keys and more, too long for the query of a GET
        validators = watcher.consensus.post_validators_by_ids(
            ctx.state_root, pubkeys, timeout=REGISTRY_TIMEOUT_SECONDS, retry_strategy=REGISTRY_RETRY
        )
        if len(validators) > len(pubkeys):
            raise ValueError(f'{len(validators)} validators returned for {len(pubkeys)} keys')
        return {v.validator.pubkey.lower(): v.validator.withdrawal_credentials for v in validators}

    def _check_queue(
        self, watcher, deposits: list[DepositRequest], entries: list[PendingDeposit]
    ) -> list[DepositViolation]:
        """Replays the queue of a key that has no validator yet the way `apply_pending_deposit` will"""
        positions = self._locate(deposits, entries)

        first_valid = next(
            (
                position
                for position, entry in enumerate(entries)
                if is_valid_deposit_signature_hex(
                    entry.pubkey,
                    entry.withdrawal_credentials,
                    entry.amount,
                    entry.signature,
                    watcher.genesis_fork_version,
                )
            ),
            None,
        )

        violations = []
        for deposit, position in zip(deposits, positions):
            if first_valid is None or first_valid > position:
                # Nothing before it creates the validator and it can not either, so it is dropped
                violations.append(DepositViolation(Violation.INVALID_SIGNATURE, deposit))
                continue
            wc = entries[first_valid].withdrawal_credentials
            if violation := self._compare(deposit, wc, watcher.valid_withdrawal_addresses):
                violations.append(DepositViolation(violation, deposit, wc, 'pending deposits queue'))
        return violations

    @staticmethod
    def _locate(deposits: list[DepositRequest], entries: list[PendingDeposit]) -> list[int]:
        """
        Queue positions of the deposits of this head. They are the latest entries of the key, so they are matched
        from the end of the queue.
        """
        positions = []
        end = len(entries)
        for deposit in reversed(deposits):
            position = next(
                (
                    position
                    for position in reversed(range(end))
                    if entries[position].withdrawal_credentials.lower() == deposit.withdrawal_credentials.lower()
                    and int(entries[position].amount) == int(deposit.amount)
                    and entries[position].signature.lower() == deposit.signature.lower()
                ),
                None,
            )
            if position is None:
                # The queue is read from the state the deposit was applied to, so it can not miss it
                raise DepositNotInQueue(f'deposit [{deposit.index}] is not in the pending deposits queue')
            positions.append(position)
            end = position
        return positions[::-1]

    @staticmethod
    def _compare(deposit: DepositRequest, effective_wc: str, addresses: set[str]) -> Optional[Violation]:
        effective_type = withdrawal_credentials_type(effective_wc, addresses)
        if effective_type is None:
            return Violation.FRONT_RUN
        if effective_type != withdrawal_credentials_type(deposit.withdrawal_credentials, addresses):
            return Violation.WRONG_WITHDRAWAL_CREDENTIALS_TYPE
        return None

    def _send_alerts(
        self, watcher, ctx: ExecutionRequestsContext, violations: list[DepositViolation], made_by_lido: str
    ):
        for violation in Violation:
            if found := [v for v in violations if v.violation == violation]:
                self._send_alert(watcher, ctx, violation, found, made_by_lido)

    def _send_alert(
        self,
        watcher,
        ctx: ExecutionRequestsContext,
        violation: Violation,
        violations: list[DepositViolation],
        made_by_lido: str,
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
        description += f'\n\nMade by Lido: {made_by_lido}\n{slot_description(ctx)}'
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
