from datetime import datetime, timedelta, timezone

from src.providers.alertmanager.typings import (
    AlertBody,
    Annotations,
    GroupedAnnotations,
    GroupedLabels,
    ISODateString,
    Labels,
)

ONE_SHOT_ALERT_LIFETIME = timedelta(seconds=5)
# Has to be longer than `group_interval` of the Alertmanager route, 10m in our charts: a group is sent again with the
# alerts that are still active by then, and one that has ended is not in the list
GROUPED_ALERT_LIFETIME = timedelta(minutes=15)


def _to_iso(moment: datetime) -> ISODateString:
    return ISODateString(moment.isoformat().replace("+00:00", "") + "Z")


class CommonAlert:
    def __init__(self, name: str, severity: str):
        self.name = name
        self.severity = severity

    def build_body(self, summary: str, description: str, additional_labels=None) -> AlertBody:
        """An alert on its own: the timestamp in the name keeps Alertmanager from grouping it with any other"""
        now = datetime.now(timezone.utc)
        return AlertBody(
            startsAt=_to_iso(now),
            endsAt=_to_iso(now + ONE_SHOT_ALERT_LIFETIME),
            labels=Labels(
                alertname=self.name + str(now.timestamp() * 1000),
                severity=self.severity,
                **(additional_labels or {}),
            ),
            annotations=Annotations(
                summary=summary,
                description=description,
            ),
        )

    def build_grouped_body(
        self,
        emoji: str,
        summary: str,
        description: str,
        slot: str,
        slot_time: datetime,
        slot_details: str,
        additional_labels=None,
    ) -> AlertBody:
        """
        An alert about one slot of a series, for Alertmanager to send the series as one message with a row per slot.

        The emoji, the summary and the description have to be the same for every alert of this name: the message takes
        them from one alert of the group. The hour bounds the group, so that an OpsGenie alert nobody closed does not
        hide the next series for longer than that.
        """
        now = datetime.now(timezone.utc)
        return AlertBody(
            startsAt=_to_iso(now),
            endsAt=_to_iso(now + GROUPED_ALERT_LIFETIME),
            labels=GroupedLabels(
                alertname=self.name,
                severity=self.severity,
                slot=slot,
                hour=slot_time.astimezone(timezone.utc).strftime('%Y-%m-%dT%H'),
                **(additional_labels or {}),
            ),
            annotations=GroupedAnnotations(
                emoji=emoji,
                summary=summary,
                description=description,
                field_name=f'Slot {slot}',
                field_value=slot_details,
            ),
        )
