from dataclasses import dataclass
from typing import NewType, Optional

from src.utils.dataclass import Nested

ISODateString = NewType('ISODateString', str)


@dataclass
class Labels:
    alertname: str
    severity: str
    mentions: Optional[str] = None
    slack_mentions: Optional[str] = None


@dataclass
class Annotations:
    summary: str
    description: str


@dataclass(kw_only=True)
class GroupedLabels(Labels):
    slot: str
    # UTC hour of the slot, a part of the group key in Alertmanager
    hour: str


@dataclass(kw_only=True)
class GroupedAnnotations(Annotations):
    """`alertmanager-discord` merges alerts with a field into one table: a row per alert, the title from the first one"""

    emoji: str
    field_name: str
    field_value: str


@dataclass
class AlertBody(Nested):
    startsAt: ISODateString
    endsAt: ISODateString
    labels: Labels
    annotations: Annotations
