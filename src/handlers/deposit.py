import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from unsync import unsync

from src.alerts.common import CommonAlert
from src.handlers.handler import WatcherHandler
from src.handlers.helpers import slot_description, validator_pubkey_link
from src.keys_source.base_source import NamedKey
from src.metrics.prometheus.duration_meter import duration_meter
from src.providers.consensus.typings import (
    DepositRequest,
    FullBlockInfo,
    PendingDeposit,
)
from src.utils.deposit_signature import is_valid_deposit_signature_hex
from src.utils.execution_requests import ExecutionRequestsContext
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


class DepositHandler(WatcherHandler):
    """
    Checks that every deposit made to our withdrawal credentials ends up on a validator with them.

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
        addresses = watcher.valid_withdrawal_addresses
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

        by_pubkey: dict[str, list[DepositRequest]] = {}
        for deposit in sorted(deposits, key=lambda d: int(d.index)):
            by_pubkey.setdefault(deposit.pubkey.lower(), []).append(deposit)

        violations = self._check(watcher, ctx, by_pubkey)

        for violation in Violation:
            found = [v for v in violations if v.violation == violation]
            if found:
                self._send_alert(watcher, ctx, violation, found)

    def _check(
        self, watcher, ctx: ExecutionRequestsContext, by_pubkey: dict[str, list[DepositRequest]]
    ) -> list[DepositViolation]:
        addresses = watcher.valid_withdrawal_addresses
        # POST: a batch of deposits can carry a hundred keys and more, too long for the query of a GET
        validators = watcher.consensus.post_validators_by_ids(ctx.state_root, list(by_pubkey))
        registered = {v.validator.pubkey.lower(): v.validator.withdrawal_credentials for v in validators}

        violations = []
        for pubkey, wc in registered.items():
            for deposit in by_pubkey.get(pubkey, []):
                if violation := self._compare(deposit, wc, addresses):
                    violations.append(DepositViolation(violation, deposit, wc, 'validator registry'))

        unregistered = [pubkey for pubkey in by_pubkey if pubkey not in registered]
        if unregistered:
            queue = watcher.consensus.get_pending_deposits(ctx.state_root, set(unregistered))
            for pubkey in unregistered:
                entries = [e for e in queue if e.pubkey.lower() == pubkey]
                violations.extend(self._check_queue(watcher, ctx, by_pubkey[pubkey], entries))

        return violations

    def _check_queue(
        self, watcher, ctx: ExecutionRequestsContext, deposits: list[DepositRequest], entries: list[PendingDeposit]
    ) -> list[DepositViolation]:
        """Replays the queue of a key that has no validator yet the way `apply_pending_deposit` will"""
        entries, positions = self._locate(ctx, deposits, entries)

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
    def _locate(
        ctx: ExecutionRequestsContext, deposits: list[DepositRequest], entries: list[PendingDeposit]
    ) -> tuple[list[PendingDeposit], list[int]]:
        """
        Queue positions of the deposits of this head. They are the latest entries of the key, so they are matched
        from the end of the queue.
        """
        entries = list(entries)
        positions: list[Optional[int]] = [None] * len(deposits)
        end = len(entries)
        for i in reversed(range(len(deposits))):
            deposit = deposits[i]
            for position in reversed(range(end)):
                entry = entries[position]
                if (
                    entry.withdrawal_credentials.lower() == deposit.withdrawal_credentials.lower()
                    and int(entry.amount) == int(deposit.amount)
                    and entry.signature.lower() == deposit.signature.lower()
                ):
                    positions[i] = position
                    end = position
                    break

        for i, deposit in enumerate(deposits):
            if positions[i] is not None:
                continue
            # Should not happen with the queue read from the same state. Checked as the latest entry then, which is
            # where the deposit was appended.
            logger.warning(
                {'msg': f'Deposit [{deposit.index}] applied at block [{ctx.state_slot}] is not in the pending deposits'}
            )
            positions[i] = len(entries)
            entries.append(
                PendingDeposit(
                    pubkey=deposit.pubkey,
                    withdrawal_credentials=deposit.withdrawal_credentials,
                    amount=deposit.amount,
                    signature=deposit.signature,
                    slot=ctx.state_slot,
                )
            )

        return entries, [p for p in positions if p is not None]

    @staticmethod
    def _compare(deposit: DepositRequest, effective_wc: str, addresses: set[str]) -> Optional[Violation]:
        effective_type = withdrawal_credentials_type(effective_wc, addresses)
        if effective_type is None:
            return Violation.FRONT_RUN
        if effective_type != withdrawal_credentials_type(deposit.withdrawal_credentials, addresses):
            return Violation.WRONG_WITHDRAWAL_CREDENTIALS_TYPE
        return None

    def _send_alert(
        self, watcher, ctx: ExecutionRequestsContext, violation: Violation, violations: list[DepositViolation]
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
