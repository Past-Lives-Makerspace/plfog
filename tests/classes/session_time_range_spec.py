"""classes_tags.session_time_range: a session's times as the class pages, the printable flyer and the
Instagram story pictures write them, with "to" and never a dash (QC, 2026-12-11: PLM's outbound copy has
no en or em dashes; the auto class posts were fixed in #1623, this filter fed everything else)."""

from __future__ import annotations

import datetime

import pytest
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.instagram import when_lines
from classes.models import ClassOffering
from classes.templatetags.classes_tags import session_time_range

TZ = timezone.get_current_timezone()
DAY = datetime.date(2030, 1, 16)


def _at(hour: int, minute: int = 0, day: datetime.date = DAY) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=TZ)


class _Session:
    def __init__(self, starts_at: datetime.datetime | None, ends_at: datetime.datetime | None) -> None:
        self.starts_at, self.ends_at = starts_at, ends_at


def describe_session_time_range():
    def it_writes_the_meridiem_once_when_both_ends_share_it():
        assert session_time_range(_Session(_at(18), _at(20))) == "6 to 8 PM"
        assert session_time_range(_Session(_at(18), _at(19, 30))) == "6 to 7:30 PM"

    def it_writes_both_meridiems_across_noon():
        assert session_time_range(_Session(_at(10), _at(12))) == "10 AM to 12 PM"
        assert session_time_range(_Session(_at(10, 30), _at(12, 30))) == "10:30 AM to 12:30 PM"

    def it_writes_the_start_alone_with_no_end():
        assert session_time_range(_Session(_at(10), None)) == "10 AM"

    def it_writes_nothing_with_no_start():
        assert session_time_range(_Session(None, None)) == ""


@pytest.mark.django_db
def describe_story_picture_when_lines():
    def it_writes_a_one_off_class_with_to():
        offering = ClassOfferingFactory()
        ClassSessionFactory(class_offering=offering, starts_at=_at(10), ends_at=_at(12))
        assert when_lines(offering) == ("Wednesday, January 16, 2030", "10 AM to 12 PM")

    def it_writes_a_series_with_to_and_no_dash():
        offering = ClassOfferingFactory(scheduling_type=ClassOffering.SchedulingType.SERIES_PACKAGE)
        ClassSessionFactory(class_offering=offering, starts_at=_at(18), ends_at=_at(20))
        ClassSessionFactory(
            class_offering=offering,
            starts_at=_at(18, day=DAY + datetime.timedelta(7)),
            ends_at=_at(20, day=DAY + datetime.timedelta(7)),
        )
        lines = when_lines(offering)
        assert lines[1] == "Starts Wed, Jan 16 · 6 to 8 PM"
        assert not [line for line in lines if "–" in line or "—" in line]
