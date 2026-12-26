# pylint: disable=too-many-lines
from dataclasses import asdict
from datetime import datetime, timedelta
from unittest.mock import MagicMock

from src.handlers.consolidation import MAX_SLOT_DETAILS_LENGTH, ConsolidationHandler
from src.keys_source.base_source import NamedKey
from src.providers.alertmanager.typings import AlertBody
from src.providers.consensus.typings import (
    ConsolidationRequest,
    PendingConsolidation,
    Validator,
    ValidatorState,
    ValidatorStatus,
)
from tests.execution_requests.helpers import (
    GLOAS_HEAD_SLOT,
    GLOAS_PARENT_SLOT,
    gen_random_pubkey,
    create_gloas_head_with_parent_requests,
    create_sample_block,
    create_validator,
    gen_random_address,
    random_hex,
)
from tests.execution_requests.stubs import TestValidator, WatcherStub


def test_consolidation_foreign_source_and_target_pubkey_from_user_withdrawal_address(
    watcher: WatcherStub, withdrawal_address: str
):
    random_source_pubkey = gen_random_pubkey()
    random_target_pubkey = gen_random_pubkey()

    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=random_source_pubkey,
                target_pubkey=random_target_pubkey,
            )
        ]
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) >= 3

    general_user_withdrawal_address_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert general_user_withdrawal_address_alert is not None

    assert general_user_withdrawal_address_alert.labels.severity == 'critical'
    assert (
        general_user_withdrawal_address_alert.annotations.summary
        == "**🚨🚨🚨 Validator consolidation was requested from Withdrawal Vault source address**"
    )
    assert withdrawal_address in general_user_withdrawal_address_alert.annotations.description
    assert random_source_pubkey in general_user_withdrawal_address_alert.annotations.description
    assert random_target_pubkey in general_user_withdrawal_address_alert.annotations.description
    assert block.message.slot in general_user_withdrawal_address_alert.annotations.description

    foreign_source_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationUserWithdrawalAddressForeignSourcePubkey')
        ),
        None,
    )
    assert foreign_source_alert is not None

    foreign_target_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationUserWithdrawalAddressForeignTargetPubkey')
        ),
        None,
    )
    assert foreign_target_alert is not None


def test_consolidation_foreign_source_pubkey_from_user_withdrawal_address(
    user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    random_source_pubkey = gen_random_pubkey()

    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=random_source_pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) >= 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    foreign_source_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationUserWithdrawalAddressForeignSourcePubkey')
        ),
        None,
    )
    assert foreign_source_alert is not None
    assert foreign_source_alert.labels.severity == 'critical'
    assert (
        foreign_source_alert.annotations.summary
        == "**🚨🚨🚨 Validator consolidation was requested for foreign source validator from Withdrawal Vault address**"
    )
    assert withdrawal_address in foreign_source_alert.annotations.description
    assert random_source_pubkey in foreign_source_alert.annotations.description
    assert user_validator_2.pubkey in foreign_source_alert.annotations.description
    assert block.message.slot in foreign_source_alert.annotations.description


def test_consolidation_foreign_target_pubkey_from_user_withdrawal_address(
    user_validator_1: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    random_target_pubkey = gen_random_pubkey()

    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=random_target_pubkey,
            )
        ]
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) >= 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    foreign_target_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationUserWithdrawalAddressForeignTargetPubkey')
        ),
        None,
    )
    assert foreign_target_alert is not None
    assert foreign_target_alert.labels.severity == 'critical'
    assert (
        foreign_target_alert.annotations.summary
        == "**🚨🚨🚨 Validator consolidation was requested from Withdrawal Vault address to foreign target validator**"
    )
    assert withdrawal_address in foreign_target_alert.annotations.description
    assert user_validator_1.pubkey in foreign_target_alert.annotations.description
    assert random_target_pubkey in foreign_target_alert.annotations.description
    assert block.message.slot in foreign_target_alert.annotations.description


def test_consolidation_foreign_withdrawal_address_user_source_pubkey(
    user_validator_1: TestValidator, watcher: WatcherStub
):
    random_source_address = gen_random_address()
    random_target_pubkey = gen_random_pubkey()

    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=random_source_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=random_target_pubkey,
            )
        ]
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 1
    alert = watcher.alertmanager.sent_alerts[0]
    assert alert.labels.alertname.startswith('HeadWatcherConsolidationUserSourcePubkey')
    assert alert.labels.severity == 'info'
    assert (
        alert.annotations.summary
        == "**⚠️⚠️⚠️ Consolidation was requested for our validators (not from Withdrawal Vault address)**"
    )
    assert random_source_address in alert.annotations.description
    assert user_validator_1.pubkey in alert.annotations.description
    assert random_target_pubkey in alert.annotations.description
    assert block.message.slot in alert.annotations.description


def test_consolidation_foreign_withdrawal_address_user_target_pubkey(
    user_validator_2: TestValidator, watcher: WatcherStub
):
    random_source_address = gen_random_address()
    random_source_pubkey = gen_random_pubkey()

    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=random_source_address,
                source_pubkey=random_source_pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 1
    alert = watcher.alertmanager.sent_alerts[0]
    assert alert.labels.alertname.startswith('HeadWatcherConsolidationUserTargetPubkey')
    assert alert.labels.severity == 'info'
    assert (
        alert.annotations.summary
        == "**⚠️⚠️⚠️ Someone attempts to consolidate their validators to our validators (not from Withdrawal Vault address)**"
    )
    assert random_source_address in alert.annotations.description
    assert random_source_pubkey in alert.annotations.description
    assert user_validator_2.pubkey in alert.annotations.description
    assert block.message.slot in alert.annotations.description


def test_gloas_alerts_are_built_from_the_requests_of_the_parent_payload(watcher: WatcherStub, withdrawal_address: str):
    """After Glamsterdam (EIP-7732) the same requests must produce the same alerts"""
    random_source_pubkey = gen_random_pubkey()
    random_target_pubkey = gen_random_pubkey()

    head = create_gloas_head_with_parent_requests(
        watcher,
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=random_source_pubkey,
                target_pubkey=random_target_pubkey,
            )
        ],
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, head)
    task.result()

    alert_names = [alert.labels.alertname for alert in watcher.alertmanager.sent_alerts]
    assert any(name.startswith('HeadWatcherConsolidationSourceWithdrawalAddress') for name in alert_names)
    assert any(
        name.startswith('HeadWatcherConsolidationUserWithdrawalAddressForeignSourcePubkey') for name in alert_names
    )
    assert any(
        name.startswith('HeadWatcherConsolidationUserWithdrawalAddressForeignTargetPubkey') for name in alert_names
    )

    description = watcher.alertmanager.sent_alerts[0].annotations.description
    assert withdrawal_address in description
    assert random_source_pubkey in description
    assert random_target_pubkey in description
    # The request was published in the parent slot and applied at the head slot, both are shown
    assert f'Slot: [{GLOAS_PARENT_SLOT}]' in description
    assert f'applied at [{GLOAS_HEAD_SLOT}]' in description


def test_gloas_validator_state_is_read_at_the_state_the_requests_were_applied_to(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    """
    A consolidation moves its source to `active_exiting` and gets queued only when it is applied,
    which happens one block after it was published, so the state to ask is the one left behind by
    the head. Reading the state of the parent instead would report every accepted consolidation as
    invalid and rejected.
    """
    head = create_gloas_head_with_parent_requests(
        watcher,
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ],
    )

    watcher.consensus.get_validators = MagicMock(
        return_value=[
            create_validator('1', user_validator_1.pubkey, ValidatorStatus.ACTIVE_EXITING),
            create_validator('2', user_validator_2.pubkey, ValidatorStatus.ACTIVE_ONGOING),
        ]
    )
    watcher.consensus.get_pending_consolidations = MagicMock(
        return_value=[PendingConsolidation(source_index='1', target_index='2')]
    )

    handler = ConsolidationHandler()

    task = handler.handle(watcher, head)
    task.result()

    assert watcher.consensus.get_validators.call_args.args[0] == head.message.state_root
    assert watcher.consensus.get_pending_consolidations.call_args.args[0] == head.message.state_root

    alert_names = [alert.labels.alertname for alert in watcher.alertmanager.sent_alerts]
    assert not any(name.startswith('HeadWatcherConsolidationInvalidStatus') for name in alert_names)
    assert not any(name.startswith('HeadWatcherConsolidationCLRejected') for name in alert_names)


def test_gloas_vebo_lookup_uses_the_el_block_number_the_state_has(
    user_validator_1: TestValidator,
    user_validator_2: TestValidator,
    watcher: WatcherStub,
    withdrawal_address: str,
    monkeypatch,
):
    """The payload the state already has is named by the parent block hash of the bid of the head"""
    head = create_gloas_head_with_parent_requests(
        watcher,
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ],
    )

    watcher.consensus.get_validators = MagicMock(
        return_value=[
            create_validator('1', user_validator_1.pubkey, ValidatorStatus.ACTIVE_EXITING),
            create_validator('2', user_validator_2.pubkey, ValidatorStatus.ACTIVE_ONGOING),
        ]
    )
    watcher.consensus.get_pending_consolidations = MagicMock(
        return_value=[PendingConsolidation(source_index='1', target_index='2')]
    )
    watcher.execution = MagicMock()
    watcher.execution.eth.get_block = MagicMock(return_value=MagicMock(number=31))

    lookup = MagicMock(side_effect=lambda _watcher, _el_block_number, exits_info: exits_info)
    monkeypatch.setattr('src.handlers.consolidation.get_last_requested_validator_exit_indexes', lookup)

    handler = ConsolidationHandler()

    task = handler.handle(watcher, head)
    task.result()

    assert lookup.call_args.args[1] == 31
    assert (
        watcher.execution.eth.get_block.call_args.args[0]
        == head.message.body.signed_execution_payload_bid.message.parent_block_hash
    )


def test_gloas_not_revealed_parent_payload_produces_no_alerts(watcher: WatcherStub, withdrawal_address: str):
    """The head is built on the branch without the parent payload, so its requests were not applied"""
    head = create_gloas_head_with_parent_requests(
        watcher,
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=gen_random_pubkey(),
                target_pubkey=gen_random_pubkey(),
            )
        ],
    )
    head.message.body.signed_execution_payload_bid.message.parent_block_hash = random_hex(32)

    handler = ConsolidationHandler()

    task = handler.handle(watcher, head)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 0


def test_gloas_alerts_survive_a_parent_block_that_can_not_be_read(watcher: WatcherStub, withdrawal_address: str):
    """The requests are in the head block itself, so a failed lookup of the parent costs the slot only"""
    head = create_gloas_head_with_parent_requests(
        watcher,
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=gen_random_pubkey(),
                target_pubkey=gen_random_pubkey(),
            )
        ],
    )
    watcher.consensus.get_block_details = MagicMock(side_effect=ConnectionError('boom'))

    handler = ConsolidationHandler()

    task = handler.handle(watcher, head)
    task.result()

    alert_names = [alert.labels.alertname for alert in watcher.alertmanager.sent_alerts]
    assert any(name.startswith('HeadWatcherConsolidationSourceWithdrawalAddress') for name in alert_names)


def test_absence_of_alerts_on_foreign_validators(watcher: WatcherStub):
    random_source_address = gen_random_address()
    random_source_pubkey = gen_random_pubkey()
    random_target_pubkey = gen_random_pubkey()

    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=random_source_address,
                source_pubkey=random_source_pubkey,
                target_pubkey=random_target_pubkey,
            )
        ]
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 0


def test_over_deposit_consolidation(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='1024000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    source_validator = Validator(
        index='1',
        balance='1025000000001',
        status=ValidatorStatus.ACTIVE_EXITING,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='1024000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    target_validator = Validator(
        index='2',
        balance='1024000000001',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])

    pending_consolidation = PendingConsolidation(
        source_index='1',
        target_index='2',
    )
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[pending_consolidation])

    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) >= 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    over_deposit_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationOverDeposit')
        ),
        None,
    )
    assert over_deposit_consolidation_alert is not None
    assert over_deposit_consolidation_alert.labels.severity == 'critical'
    assert (
        over_deposit_consolidation_alert.annotations.summary
        == "**Slots with consolidations that add up to more than 2049 ETH**"
    )
    assert over_deposit_consolidation_alert.annotations.field_name == 'Slot 33'
    assert over_deposit_consolidation_alert.annotations.field_value.startswith(
        'Test operator 1 1 → Test operator 2 2 (1025.00 + 1024.00 ETH)'
    )

    rejected_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationCLRejected')
        ),
        None,
    )
    assert rejected_consolidation_alert is None


def test_invalid_source_consolidation_status(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000',
        withdrawable_epoch='2000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.PENDING_INITIALIZED,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[])

    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    rejected_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationCLRejected')
        ),
        None,
    )
    assert rejected_consolidation_alert is not None
    assert rejected_consolidation_alert.annotations.field_value.startswith(
        'Test operator 1 1 → Test operator 2 2 (source pending_initialized)'
    )


def test_invalid_target_consolidation_status(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_EXITING,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000',
        withdrawable_epoch='2000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_EXITING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[])

    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    rejected_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationCLRejected')
        ),
        None,
    )
    assert rejected_consolidation_alert is not None
    assert rejected_consolidation_alert.annotations.field_value.startswith(
        'Test operator 1 1 → Test operator 2 2 (source active_exiting, target active_exiting)'
    )


def test_slashed_source_consolidation(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=True,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000',
        withdrawable_epoch='2000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_SLASHED,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[])

    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    rejected_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationCLRejected')
        ),
        None,
    )
    assert rejected_consolidation_alert is not None
    assert rejected_consolidation_alert.annotations.field_value.startswith(
        'Test operator 1 1 → Test operator 2 2 (source active_slashed)'
    )


def test_slashed_target_consolidation(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=True,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000',
        withdrawable_epoch='2000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_SLASHED,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[])

    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    rejected_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationCLRejected')
        ),
        None,
    )
    assert rejected_consolidation_alert is not None
    assert rejected_consolidation_alert.annotations.field_value.startswith(
        'Test operator 1 1 → Test operator 2 2 (target active_slashed)'
    )


def test_rejected_consolidation(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000',
        withdrawable_epoch='2000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.PENDING_INITIALIZED,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[])

    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    rejected_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationCLRejected')
        ),
        None,
    )
    assert rejected_consolidation_alert is not None
    assert rejected_consolidation_alert.labels.severity == 'critical'
    assert rejected_consolidation_alert.annotations.summary == "**Slots with validator consolidations rejected on CL**"
    assert rejected_consolidation_alert.annotations.field_name == 'Slot 33'
    assert (
        rejected_consolidation_alert.annotations.field_value
        == 'Test operator 1 1 → Test operator 2 2 (source pending_initialized) [explorer](https://mainnet.beaconcha.in/slot/33)'
    )


def test_no_rejected_consolidation_alert_for_accepted_consolidations(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_EXITING,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])

    pending_consolidation = PendingConsolidation(
        source_index='1',
        target_index='2',
    )
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[pending_consolidation])

    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 1

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    rejected_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationCLRejected')
        ),
        None,
    )
    assert rejected_consolidation_alert is None


def test_consolidation_for_source_requested_to_exit_by_vebo(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_EXITING,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])

    pending_consolidation = PendingConsolidation(
        source_index='1',
        target_index='2',
    )
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[pending_consolidation])

    handler = ConsolidationHandler()
    handler.last_requested_exit_indexes = {1000: set()}
    handler.last_requested_exit_indexes[1000].add(1)

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) >= 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    requested_to_exit_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationRequestedToExit')
        ),
        None,
    )
    assert requested_to_exit_consolidation_alert is not None
    assert requested_to_exit_consolidation_alert.labels.severity == 'critical'
    assert (
        requested_to_exit_consolidation_alert.annotations.summary
        == "**Slots with consolidations of validators that were requested to exit by VEBO**"
    )
    assert requested_to_exit_consolidation_alert.annotations.field_name == 'Slot 33'
    assert requested_to_exit_consolidation_alert.annotations.field_value.startswith(
        'Test operator 1 1 → Test operator 2 2 (source exit requested by VEBO)'
    )


def test_consolidation_for_target_requested_to_exit_by_vebo(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ]
    )

    source_validator_state = ValidatorState(
        pubkey=user_validator_1.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    source_validator = Validator(
        index='1',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_EXITING,
        validator=source_validator_state,
    )

    target_validator_state = ValidatorState(
        pubkey=user_validator_2.pubkey,
        withdrawal_credentials=withdrawal_address,
        effective_balance='32000000000',
        slashed=False,
        activation_eligibility_epoch='2048',
        activation_epoch='2048',
        exit_epoch='1000000000',
        withdrawable_epoch='1000000000',
    )
    target_validator = Validator(
        index='2',
        balance='32000000000',
        status=ValidatorStatus.ACTIVE_ONGOING,
        validator=target_validator_state,
    )

    watcher.consensus.get_validators = MagicMock(return_value=[source_validator, target_validator])

    pending_consolidation = PendingConsolidation(
        source_index='1',
        target_index='2',
    )
    watcher.consensus.get_pending_consolidations = MagicMock(return_value=[pending_consolidation])

    handler = ConsolidationHandler()
    handler.last_requested_exit_indexes = {1000: set()}
    handler.last_requested_exit_indexes[1000].add(2)

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) >= 2

    user_wa_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
        ),
        None,
    )
    assert user_wa_alert is not None

    requested_to_exit_consolidation_alert = next(
        (
            alert
            for alert in watcher.alertmanager.sent_alerts
            if alert.labels.alertname.startswith('HeadWatcherConsolidationRequestedToExit')
        ),
        None,
    )
    assert requested_to_exit_consolidation_alert is not None
    assert requested_to_exit_consolidation_alert.labels.severity == 'critical'
    assert (
        requested_to_exit_consolidation_alert.annotations.summary
        == "**Slots with consolidations of validators that were requested to exit by VEBO**"
    )
    assert requested_to_exit_consolidation_alert.annotations.field_name == 'Slot 33'
    assert requested_to_exit_consolidation_alert.annotations.field_value.startswith(
        'Test operator 1 1 → Test operator 2 2 (target exit requested by VEBO)'
    )


def test_group_similar_alerts(user_validator_1: TestValidator, watcher: WatcherStub):
    random_source_address = gen_random_address()
    random_target_pubkey_1 = gen_random_pubkey()
    random_target_pubkey_2 = gen_random_pubkey()

    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=random_source_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=random_target_pubkey_1,
            ),
            ConsolidationRequest(
                source_address=random_source_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=random_target_pubkey_2,
            ),
        ]
    )
    handler = ConsolidationHandler()

    task = handler.handle(watcher, block)
    task.result()

    assert len(watcher.alertmanager.sent_alerts) == 1
    alert = watcher.alertmanager.sent_alerts[0]
    assert alert.labels.alertname.startswith('HeadWatcherConsolidationUserSourcePubkey')
    assert alert.labels.severity == 'info'
    assert (
        alert.annotations.summary
        == "**⚠️⚠️⚠️ Consolidation was requested for our validators (not from Withdrawal Vault address)**"
    )
    assert random_source_address in alert.annotations.description
    assert user_validator_1.pubkey in alert.annotations.description
    assert random_target_pubkey_1 in alert.annotations.description
    assert random_target_pubkey_2 in alert.annotations.description
    assert block.message.slot in alert.annotations.description


def add_user_validator(watcher: WatcherStub, operator: str) -> str:
    pubkey = gen_random_pubkey()
    watcher.user_keys[pubkey] = NamedKey(key=pubkey, operatorName=operator, operatorIndex='1', moduleIndex='1')
    return pubkey


def handle_consolidations(
    handler: ConsolidationHandler,
    watcher: WatcherStub,
    consolidations: list[tuple[Validator, Validator]],
    accepted: bool = False,
    slot: str = '33',
) -> list[AlertBody]:
    """Alerts about the slot, but for the one every consolidation from our withdrawal address has"""
    (withdrawal_address,) = watcher.valid_withdrawal_addresses
    block = create_sample_block(
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=source.validator.pubkey,
                target_pubkey=target.validator.pubkey,
            )
            for source, target in consolidations
        ]
    )
    block.message.slot = slot
    watcher.consensus.get_validators = MagicMock(return_value=[v for pair in consolidations for v in pair])
    watcher.consensus.get_pending_consolidations = MagicMock(
        return_value=[
            PendingConsolidation(source_index=source.index, target_index=target.index)
            for source, target in consolidations
            if accepted
        ]
    )
    watcher.alertmanager.sent_alerts.clear()

    handler.handle(watcher, block).result()

    return [
        alert
        for alert in watcher.alertmanager.sent_alerts
        if not alert.labels.alertname.startswith('HeadWatcherConsolidationSourceWithdrawalAddress')
    ]


def test_rejected_consolidations_of_validators_requested_to_exit_are_one_alert(
    watcher: WatcherStub, withdrawal_address: str
):
    """Slot 15955893 of mainnet: two alerts about it, and as many about each of the 26 slots around, called NOM 54 times"""
    source_1 = create_validator('877971', add_user_validator(watcher, 'HashKey Cloud'), ValidatorStatus.ACTIVE_EXITING)
    source_2 = create_validator('877970', add_user_validator(watcher, 'HashKey Cloud'), ValidatorStatus.ACTIVE_EXITING)
    target = create_validator(
        '2372127', add_user_validator(watcher, 'HashKey Cloud-PTO'), ValidatorStatus.ACTIVE_ONGOING
    )
    handler = ConsolidationHandler()
    handler.last_requested_exit_indexes = {1: {877971, 877970}}

    alerts = handle_consolidations(handler, watcher, [(source_1, target), (source_2, target)], slot='15955893')

    assert [alert.labels.alertname for alert in alerts] == ['HeadWatcherConsolidationCLRejected']
    assert alerts[0].annotations.field_name == 'Slot 15955893'
    assert alerts[0].annotations.field_value == (
        'HashKey Cloud 877971, 877970 → HashKey Cloud-PTO 2372127 (source active_exiting, source exit requested by VEBO) '
        '[explorer](https://mainnet.beaconcha.in/slot/15955893)'
    )


def test_problem_alerts_of_an_hour_make_one_alertmanager_group(watcher: WatcherStub, withdrawal_address: str):
    source = create_validator('1', add_user_validator(watcher, 'Operator'), ValidatorStatus.ACTIVE_ONGOING)
    target = create_validator('2', add_user_validator(watcher, 'Operator'), ValidatorStatus.ACTIVE_ONGOING)
    handler = ConsolidationHandler()

    # The last two slots of 14:00-15:00 UTC on December 26, 2026, and the first one after them
    (first,), (second,), (next_hour,) = (
        handle_consolidations(handler, watcher, [(source, target)], slot=slot)
        for slot in ('15956097', '15956098', '15956099')
    )

    assert asdict(first.labels) == {
        'alertname': 'HeadWatcherConsolidationCLRejected',
        'severity': 'critical',
        'mentions': None,
        'slack_mentions': None,
        'slot': '15956097',
        'hour': '2026-12-26T14',
    }
    assert asdict(second.labels) == asdict(first.labels) | {'slot': '15956098'}
    assert asdict(next_hour.labels) == asdict(first.labels) | {'slot': '15956099', 'hour': '2026-12-26T15'}

    # The bridge takes the title from one alert of the group, so only the row may differ
    for alert in (second, next_hour):
        assert alert.annotations.emoji == first.annotations.emoji
        assert alert.annotations.summary == first.annotations.summary
        assert alert.annotations.description == first.annotations.description
        assert alert.annotations.field_name != first.annotations.field_name

    # Longer than the 10 minutes Alertmanager waits before it sends the group again
    lifetime = datetime.fromisoformat(first.endsAt) - datetime.fromisoformat(first.startsAt)
    assert lifetime == timedelta(minutes=15)


def test_consolidations_that_differ_are_on_separate_lines(watcher: WatcherStub, withdrawal_address: str):
    source_1 = create_validator('1', add_user_validator(watcher, 'Operator'), ValidatorStatus.ACTIVE_ONGOING)
    target_1 = create_validator('2', add_user_validator(watcher, 'Operator'), ValidatorStatus.ACTIVE_ONGOING)
    source_2 = create_validator('3', add_user_validator(watcher, 'Operator'), ValidatorStatus.ACTIVE_SLASHED)
    target_2 = create_validator('4', add_user_validator(watcher, 'Another'), ValidatorStatus.WITHDRAWAL_DONE)

    (alert,) = handle_consolidations(ConsolidationHandler(), watcher, [(source_1, target_1), (source_2, target_2)])

    assert alert.annotations.field_value == (
        'Operator 1 → 2\n'
        'Operator 3 → Another 4 (source active_slashed, target withdrawal_done) '
        '[explorer](https://mainnet.beaconcha.in/slot/33)'
    )


def test_details_of_a_slot_fit_into_a_row_of_the_table(watcher: WatcherStub, withdrawal_address: str):
    def details(name_length: int) -> str:
        source = create_validator(
            '1', add_user_validator(watcher, 's' * name_length), ValidatorStatus.WITHDRAWAL_POSSIBLE
        )
        target = create_validator('2', add_user_validator(watcher, 't' * name_length), ValidatorStatus.ACTIVE_ONGOING)
        (alert,) = handle_consolidations(ConsolidationHandler(), watcher, [(source, target)])
        return alert.annotations.field_value

    names = 's' * 60 + ' 1 → ' + 't' * 60 + ' 2'
    assert details(60) == f'{names} (source withdrawal_possible)'  # no room for the link

    cut = details(100)
    assert len(cut) == MAX_SLOT_DETAILS_LENGTH
    assert cut.startswith('s' * 100 + ' 1 → ttt') and cut.endswith('t…')


def test_accepted_consolidation_of_validators_in_unexpected_status(watcher: WatcherStub, withdrawal_address: str):
    source = create_validator('1', add_user_validator(watcher, 'Operator'), ValidatorStatus.ACTIVE_EXITING)
    target = create_validator('2', add_user_validator(watcher, 'Operator'), ValidatorStatus.ACTIVE_SLASHED)

    (alert,) = handle_consolidations(ConsolidationHandler(), watcher, [(source, target)], accepted=True)

    assert alert.labels.alertname == 'HeadWatcherConsolidationInvalidStatus'
    assert alert.labels.severity == 'critical'
    assert alert.annotations.summary == "**Slots with consolidations of validators in unexpected status**"
    assert alert.annotations.field_value.startswith('Operator 1 → 2 (target active_slashed)')


def test_gloas_problem_alert_names_the_slot_the_request_was_published_in(
    user_validator_1: TestValidator, user_validator_2: TestValidator, watcher: WatcherStub, withdrawal_address: str
):
    head = create_gloas_head_with_parent_requests(
        watcher,
        consolidations=[
            ConsolidationRequest(
                source_address=withdrawal_address,
                source_pubkey=user_validator_1.pubkey,
                target_pubkey=user_validator_2.pubkey,
            )
        ],
    )
    watcher.consensus.get_validators = MagicMock(
        return_value=[
            create_validator('1', user_validator_1.pubkey, ValidatorStatus.ACTIVE_ONGOING),
            create_validator('2', user_validator_2.pubkey, ValidatorStatus.ACTIVE_ONGOING),
        ]
    )

    ConsolidationHandler().handle(watcher, head).result()

    alert = watcher.alertmanager.sent_alerts[-1]
    assert alert.labels.alertname == 'HeadWatcherConsolidationCLRejected'
    assert alert.labels.slot == GLOAS_PARENT_SLOT
    assert alert.annotations.field_name == f'Slot {GLOAS_PARENT_SLOT}'
