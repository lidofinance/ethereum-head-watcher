import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from unsync import unsync

from src.alerts.common import CommonAlert
from src.constants import SECONDS_PER_SLOT
from src.handlers.handler import WatcherHandler
from src.handlers.helpers import beaconchain, slot_description, validator_pubkey_link
from src.metrics.prometheus.duration_meter import duration_meter
from src.providers.consensus.typings import (
    ConsolidationRequest,
    FullBlockInfo,
    PendingConsolidation,
    Validator,
    ValidatorStatus,
)
from src.utils.execution_requests import ExecutionRequestsContext
from src.utils.exit import ValidatorExitsInfo, get_last_requested_validator_exit_indexes
from src.variables import ADDITIONAL_ALERTMANAGER_LABELS

logger = logging.getLogger()


# Slack refuses a message with more than 10,000 characters in its tables, and the bridge puts up to 50 slots into a table:
# 200 characters per row, 15 of which are the row number and the slot
MAX_SLOT_DETAILS_LENGTH = 185


@dataclass
class CheckedConsolidation:
    source_operator: str
    source_index: str
    target_operator: str
    target_index: str
    accepted: bool
    # Problems of each kind in words, empty when there are none
    unexpected_status: list[str]
    requested_to_exit: list[str]
    over_deposit: list[str]

    @property
    def problems(self) -> str:
        return ', '.join(self.unexpected_status + self.requested_to_exit + self.over_deposit)


class ConsolidationHandler(WatcherHandler):
    last_total_vebo_requests_processed = 0
    last_requested_exit_indexes: dict[int, set[int]]

    def __init__(self):
        super().__init__()
        self.last_requested_exit_indexes = {}

    @unsync
    @duration_meter()
    def handle(self, watcher, head: FullBlockInfo):  # pylint: disable=too-many-branches
        ctx = watcher.execution_requests(head)

        if not ctx.consolidations:
            logger.info(
                {"msg": f"No consolidation requests applied at block [{head.message.slot}] (source: {ctx.source})"}
            )
            return

        user_wa = []
        user_wa_foreign_source_pubkey = []
        user_wa_foreign_target_pubkey = []
        user_wa_user_source_target_pubkey = []
        foreign_wa_user_source_pubkey = []
        foreign_wa_user_target_pubkey = []
        for consolidation in ctx.consolidations:
            if consolidation.source_address in watcher.valid_withdrawal_addresses:
                user_wa.append(consolidation)

                if consolidation.source_pubkey not in watcher.user_keys:
                    user_wa_foreign_source_pubkey.append(consolidation)
                if consolidation.target_pubkey not in watcher.user_keys:
                    user_wa_foreign_target_pubkey.append(consolidation)
                if (
                    consolidation.source_pubkey in watcher.user_keys
                    and consolidation.target_pubkey in watcher.user_keys
                ):
                    user_wa_user_source_target_pubkey.append(consolidation)
            else:
                if consolidation.source_pubkey in watcher.user_keys:
                    foreign_wa_user_source_pubkey.append(consolidation)
                if consolidation.target_pubkey in watcher.user_keys:
                    foreign_wa_user_target_pubkey.append(consolidation)
            # in the future we should check the type of validator WC:
            # if it is 0x02 and source_address == WCs of source validator - It's donation!

        if user_wa:
            self._send_withdrawals_address(watcher, ctx, user_wa)
        if user_wa_foreign_source_pubkey:
            self._send_user_withdrawal_address_foreign_source_pubkey(watcher, ctx, user_wa_foreign_source_pubkey)
        if user_wa_foreign_target_pubkey:
            self._send_user_withdrawal_address_foreign_target_pubkey(watcher, ctx, user_wa_foreign_target_pubkey)
        if foreign_wa_user_source_pubkey:
            self._send_foreign_withdrawal_address_user_source_pubkey(watcher, ctx, foreign_wa_user_source_pubkey)
        if foreign_wa_user_target_pubkey:
            self._send_foreign_withdrawal_address_user_target_pubkey(watcher, ctx, foreign_wa_user_target_pubkey)
        if user_wa_user_source_target_pubkey:
            self._process_user_withdrawal_address_user_source_target_pubkey(
                watcher, ctx, user_wa_user_source_target_pubkey
            )

    def _process_user_withdrawal_address_user_source_target_pubkey(
        self, watcher, ctx: ExecutionRequestsContext, consolidations: list[ConsolidationRequest]
    ):
        # `state_root` is the state of the slot the requests were applied at: the only one where
        # validator statuses and the pending consolidations queue mean what is checked here, taken by
        # root so that a reorg can not answer for another branch of the chain
        pubkeys = list({pk for c in consolidations for pk in (c.source_pubkey, c.target_pubkey)})
        validators = watcher.consensus.get_validators(ctx.state_root, pubkeys)
        pending_consolidations = watcher.consensus.get_pending_consolidations(ctx.state_root)
        self._update_last_requested_exit_indexes(watcher, ctx.el_block_number)

        all_exit_indexes = set().union(*self.last_requested_exit_indexes.values())

        checked = [
            self._check_consolidation(watcher, c, validators, pending_consolidations, all_exit_indexes)
            for c in consolidations
        ]
        accepted = [c for c in checked if c.accepted]

        if over_deposit := [c for c in accepted if c.over_deposit]:
            self._send_over_deposit(watcher, ctx, over_deposit)
        if invalid_status := [c for c in accepted if c.unexpected_status]:
            self._send_invalid_status(watcher, ctx, invalid_status)
        # Nothing came of a rejected request, so its problems are only the likely reasons and do not need their own alerts
        if rejected := [c for c in checked if not c.accepted]:
            self._send_rejected(watcher, ctx, rejected)
        if requested_to_exit := [c for c in accepted if c.requested_to_exit]:
            self._send_requested_to_exit(watcher, ctx, requested_to_exit)

    @staticmethod
    def _check_consolidation(
        watcher,
        consolidation: ConsolidationRequest,
        validators: list[Validator],
        pending_consolidations: list[PendingConsolidation],
        exit_indexes: set[int],
    ) -> CheckedConsolidation:
        source = next((v for v in validators if v.validator.pubkey == consolidation.source_pubkey), None)
        target = next((v for v in validators if v.validator.pubkey == consolidation.target_pubkey), None)

        if source is None:
            raise ValueError(f'Unknown source validator pubkey: {consolidation.source_pubkey}')
        if target is None:
            raise ValueError(f'Unknown target validator pubkey: {consolidation.target_pubkey}')

        accepted = any(
            pc.source_index == source.index and pc.target_index == target.index for pc in pending_consolidations
        )

        # An accepted request makes its source exit, a rejected one leaves both validators as they were
        source_status = ValidatorStatus.ACTIVE_EXITING if accepted else ValidatorStatus.ACTIVE_ONGOING
        sides = (('source', source, source_status), ('target', target, ValidatorStatus.ACTIVE_ONGOING))

        source_balance, target_balance = int(source.balance), int(target.balance)
        over_deposit = []
        if source_balance + target_balance > 2049000000000:
            over_deposit.append(f'{source_balance / 10**9:.2f} + {target_balance / 10**9:.2f} ETH')

        return CheckedConsolidation(
            source_operator=watcher.user_keys[consolidation.source_pubkey].operatorName,
            source_index=source.index,
            target_operator=watcher.user_keys[consolidation.target_pubkey].operatorName,
            target_index=target.index,
            accepted=accepted,
            unexpected_status=[f'{side} {v.status}' for side, v, expected in sides if v.status != expected],
            requested_to_exit=[f'{side} exit requested by VEBO' for side, v, _ in sides if int(v.index) in exit_indexes],
            over_deposit=over_deposit,
        )

    def _send_withdrawals_address(self, watcher, ctx, consolidations: list[ConsolidationRequest]):
        alert = CommonAlert(name="HeadWatcherConsolidationSourceWithdrawalAddress", severity="critical")
        summary = "**🚨🚨🚨 Validator consolidation was requested from Withdrawal Vault source address**"
        self._send_alert(watcher, ctx, alert, summary, consolidations, ADDITIONAL_ALERTMANAGER_LABELS)

    def _send_user_withdrawal_address_foreign_source_pubkey(
        self, watcher, ctx, consolidations: list[ConsolidationRequest]
    ):
        alert = CommonAlert(
            name="HeadWatcherConsolidationUserWithdrawalAddressForeignSourcePubkey", severity="critical"
        )
        summary = (
            "**🚨🚨🚨 Validator consolidation was requested for foreign source validator from Withdrawal Vault address**"
        )
        self._send_alert(watcher, ctx, alert, summary, consolidations, ADDITIONAL_ALERTMANAGER_LABELS)

    def _send_user_withdrawal_address_foreign_target_pubkey(
        self, watcher, ctx, consolidations: list[ConsolidationRequest]
    ):
        alert = CommonAlert(
            name="HeadWatcherConsolidationUserWithdrawalAddressForeignTargetPubkey", severity="critical"
        )
        summary = (
            "**🚨🚨🚨 Validator consolidation was requested from Withdrawal Vault address to foreign target validator**"
        )
        self._send_alert(watcher, ctx, alert, summary, consolidations, ADDITIONAL_ALERTMANAGER_LABELS)

    def _send_foreign_withdrawal_address_user_source_pubkey(
        self, watcher, ctx, consolidations: list[ConsolidationRequest]
    ):
        alert = CommonAlert(name="HeadWatcherConsolidationUserSourcePubkey", severity="info")
        summary = "**⚠️⚠️⚠️ Consolidation was requested for our validators (not from Withdrawal Vault address)**"
        self._send_alert(watcher, ctx, alert, summary, consolidations)

    def _send_foreign_withdrawal_address_user_target_pubkey(
        self, watcher, ctx, consolidations: list[ConsolidationRequest]
    ):
        alert = CommonAlert(name="HeadWatcherConsolidationUserTargetPubkey", severity="info")
        summary = (
            "**⚠️⚠️⚠️ Someone attempts to consolidate their validators to our validators (not from Withdrawal Vault address)**"
        )
        self._send_alert(watcher, ctx, alert, summary, consolidations)

    def _send_rejected(self, watcher, ctx: ExecutionRequestsContext, consolidations: list[CheckedConsolidation]):
        alert = CommonAlert(name="HeadWatcherConsolidationCLRejected", severity="critical")
        summary = "**Slots with validator consolidations rejected on CL**"
        description = (
            "The consensus layer ignored these requests, the stake stays on the source validators. "
            "Likely reasons are in brackets."
        )
        self._send_grouped_alert(watcher, ctx, alert, "🚨🚨🚨", summary, description, consolidations)

    def _send_over_deposit(self, watcher, ctx: ExecutionRequestsContext, consolidations: list[CheckedConsolidation]):
        alert = CommonAlert(name="HeadWatcherConsolidationOverDeposit", severity="critical")
        summary = "**Slots with consolidations that add up to more than 2049 ETH**"
        description = "The consensus layer accepted these requests. Source and target balances are in brackets."
        self._send_grouped_alert(watcher, ctx, alert, "⚠️⚠️⚠️", summary, description, consolidations)

    def _send_invalid_status(self, watcher, ctx: ExecutionRequestsContext, consolidations: list[CheckedConsolidation]):
        alert = CommonAlert(name="HeadWatcherConsolidationInvalidStatus", severity="critical")
        summary = "**Slots with consolidations of validators in unexpected status**"
        description = (
            "The consensus layer accepted these requests. Source must be active_exiting, target must be active_ongoing."
        )
        self._send_grouped_alert(watcher, ctx, alert, "⚠️⚠️⚠️", summary, description, consolidations)

    def _send_requested_to_exit(
        self, watcher, ctx: ExecutionRequestsContext, consolidations: list[CheckedConsolidation]
    ):
        alert = CommonAlert(name="HeadWatcherConsolidationRequestedToExit", severity="critical")
        summary = "**Slots with consolidations of validators that were requested to exit by VEBO**"
        description = "The consensus layer accepted these requests."
        self._send_grouped_alert(watcher, ctx, alert, "⚠️⚠️⚠️", summary, description, consolidations)

    def _send_grouped_alert(
        self,
        watcher,
        ctx: ExecutionRequestsContext,
        alert: CommonAlert,
        emoji: str,
        summary: str,
        description: str,
        consolidations: list[CheckedConsolidation],
    ) -> None:
        """
        A block has at most two consolidation requests, so a batch of an operator takes dozens of slots in a row and
        would call people as many times
        """
        slot = ctx.request_slot
        slot_time = datetime.fromtimestamp(watcher.genesis_time + int(slot) * SECONDS_PER_SLOT, timezone.utc)
        details = self._describe_slot(slot, consolidations)
        self.send_alert(
            watcher,
            alert.build_grouped_body(
                emoji, summary, description, slot, slot_time, details, ADDITIONAL_ALERTMANAGER_LABELS
            ),
        )

    def _send_alert(
        self,
        watcher,
        ctx: ExecutionRequestsContext,
        alert: CommonAlert,
        summary: str,
        consolidations: list[ConsolidationRequest],
        additional_labels=None,
    ) -> None:
        description = '\n\n'.join(self._describe_consolidation(c, watcher.user_keys) for c in consolidations)
        description += f'\n\n{slot_description(ctx)}'
        self.send_alert(watcher, alert.build_body(summary, description, additional_labels))

    @staticmethod
    def _describe_consolidation(consolidation: ConsolidationRequest, keys):
        return '\n'.join(
            [
                f'- Request source address: {consolidation.source_address}',
                f'Source: {validator_pubkey_link(consolidation.source_pubkey, keys)}',
                f'Target: {validator_pubkey_link(consolidation.target_pubkey, keys)}',
            ]
        )

    @staticmethod
    def _describe_slot(slot: str, consolidations: list[CheckedConsolidation]) -> str:
        """`HashKey Cloud 877971, 877970 → HashKey Cloud-PTO 2372127 (source exit requested by VEBO) [explorer](...)`"""
        sources = defaultdict(list)
        for c in consolidations:
            sources[(c.source_operator, c.target_operator, c.target_index, c.problems)].append(c.source_index)

        lines = []
        for (source_operator, target_operator, target_index, problems), source_indexes in sources.items():
            target = target_index if target_operator == source_operator else f'{target_operator} {target_index}'
            line = f'{source_operator} {", ".join(source_indexes)} → {target}'
            lines.append(f'{line} ({problems})' if problems else line)
        details = '\n'.join(lines)

        with_link = f'{details} {beaconchain(slot, "explorer")}'
        if len(with_link) <= MAX_SLOT_DETAILS_LENGTH:
            return with_link
        if len(details) <= MAX_SLOT_DETAILS_LENGTH:
            return details
        return details[: MAX_SLOT_DETAILS_LENGTH - 1] + '…'

    @duration_meter()
    def _update_last_requested_exit_indexes(self, watcher, el_block_number: Optional[int]) -> None:
        """Update local cache with last validator indexes requested to exit by VEBO"""

        exits_info = ValidatorExitsInfo(
            last_total_requests_processed=self.last_total_vebo_requests_processed,
            last_requested_exit_indexes=self.last_requested_exit_indexes,
        )

        updated_exits_info = get_last_requested_validator_exit_indexes(watcher, el_block_number, exits_info)

        self.last_total_vebo_requests_processed = updated_exits_info.last_total_requests_processed
        self.last_requested_exit_indexes = updated_exits_info.last_requested_exit_indexes
