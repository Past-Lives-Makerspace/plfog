"""Data-migration spec for membership 0295: past permission grants get their Activity Feed rows (#1378).

Forward rewrites the old teaching and self serve kinds in place, folding the old self serve
Instructor pair into one row, then gives every ``AdminCapability``, ``GuildStaffMembership`` and
``instructor_oriented_at`` that no permission row records one ``PERMISSION_GRANTED`` row dated
with the grant's own time. Nothing is posted or emailed, a rerun changes nothing, and the reverse
puts every row back. The migration's functions run against the real app registry, which has the
same fields the historical models do, so this runs on SQLite.
"""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core import mail
from django.utils import timezone

from core.models import SiteActivity
from hub.admin_home import _permission_lines
from hub.growth import DateRange
from membership import permission_grants
from membership.models import AdminCapability, GuildStaffMembership, Member
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory, UserFactory

pytestmark = pytest.mark.django_db

_MIGRATION = importlib.import_module("membership.migrations.0295_backfill_permission_rows")
Kind = SiteActivity.Kind
WHEN = datetime(2026, 9, 3, 18, 22, tzinfo=dt_timezone.utc)
TOUR_GUIDE = AdminCapability.Capability.TOUR_GUIDE


def _forward() -> None:
    _MIGRATION.backfill(apps, None)


def _reverse() -> None:
    _MIGRATION.undo(apps, None)


def _erin() -> Member:
    return MemberFactory(preferred_name="Erinvale", full_legal_name="Quinn Ashdown")


def _capability(member: Member, capability: str, *, by: User | None, at: datetime) -> AdminCapability:
    cap = AdminCapability.objects.create(member=member, capability=capability, granted_by=by)
    AdminCapability.objects.filter(pk=cap.pk).update(created_at=at)
    return cap


def _old_row(kind: str, member: Member, *, actor: User | None, at: datetime) -> SiteActivity:
    row = SiteActivity.objects.create(kind=kind, actor=actor, target=member)  # never .log: no channel post
    SiteActivity.objects.filter(pk=row.pk).update(created_at=at)
    return row


def _granted() -> list[SiteActivity]:
    return list(SiteActivity.objects.filter(kind=Kind.PERMISSION_GRANTED).order_by("created_at", "pk"))


def _state() -> list[tuple[Any, ...]]:
    return list(SiteActivity.objects.order_by("pk").values_list("pk", "kind", "actor_id", "payload", "created_at"))


def describe_migration_0295_backfill_permission_rows():
    def describe_admin_capabilities():
        def it_gives_each_one_row_dated_and_credited_as_the_grant():
            erin, granter = _erin(), UserFactory()
            _capability(erin, TOUR_GUIDE, by=granter, at=WHEN)
            _forward()
            [row] = _granted()
            assert (row.actor_id, row.target, row.created_at) == (granter.pk, erin, WHEN)
            assert row.payload == {"grant": TOUR_GUIDE, "change": "granted", "backfill": "admin_capability"}

        def it_names_nobody_when_the_granter_was_not_recorded():
            erin = _erin()
            _capability(erin, TOUR_GUIDE, by=None, at=WHEN)
            _forward()
            [row] = _granted()
            assert row.line.headline == "Granted Tour Guide to Erinvale (Quinn Ashdown)"
            assert row.by == ""
            [line] = _permission_lines(DateRange(WHEN.date(), WHEN.date()), "", None)
            assert (line.headline, line.by) == ("Tour Guide to Erinvale (Quinn Ashdown)", "")

        def it_skips_a_grant_the_live_code_already_logged():
            erin, granter = _erin(), UserFactory()
            cap = _capability(erin, TOUR_GUIDE, by=granter, at=timezone.now() - timedelta(seconds=1))
            permission_grants.log_change(erin, cap.capability, permission_grants.GRANTED, by=granter)
            before = _state()
            _forward()
            assert _state() == before

        def it_backfills_a_regrant_whose_only_row_is_from_an_earlier_grant():
            erin = _erin()
            _capability(erin, TOUR_GUIDE, by=None, at=WHEN)
            _old_row(Kind.TOUR_GUIDE_SELF_SERVE, erin, actor=None, at=WHEN - timedelta(days=3))
            _forward()
            assert [row.created_at for row in _granted()] == [WHEN - timedelta(days=3), WHEN]

    def describe_guild_staff():
        def it_gives_each_role_a_row_naming_the_guild_and_title_with_no_actor():
            erin = _erin()
            guild = GuildFactory(name="Wood Shop")
            preset = GuildStaffMembershipFactory(guild=guild, member=erin, role=GuildStaffMembership.Role.TREASURER)
            custom = GuildStaffMembershipFactory(guild=guild, member=erin, custom=True)
            GuildStaffMembership.objects.filter(pk=preset.pk).update(created_at=WHEN)
            GuildStaffMembership.objects.filter(pk=custom.pk).update(created_at=WHEN + timedelta(hours=1))
            _forward()
            rows = _granted()
            assert [(row.actor_id, row.created_at) for row in rows] == [(None, WHEN), (None, WHEN + timedelta(hours=1))]
            assert [row.payload for row in rows] == [
                {
                    "grant": "guild_staff",
                    "change": "granted",
                    "guild_id": guild.pk,
                    "guild_name": "Wood Shop",
                    "title": title,
                    "backfill": "guild_staff",
                }
                for title in ("Treasurer", "Studio Technician")
            ]
            assert rows[0].line.headline == "Added Erinvale (Quinn Ashdown) to Wood Shop staff as Treasurer"

        def it_skips_a_role_add_staff_already_logged():
            erin, granter = _erin(), UserFactory()
            GuildFactory(name="Ceramics").add_staff(erin, role=GuildStaffMembership.Role.SECRETARY, granted_by=granter)
            before = _state()
            _forward()
            assert _state() == before

    def describe_instructors():
        def it_gives_a_member_who_can_teach_with_no_row_one_dated_when_teaching_was_turned_on():
            erin = MemberFactory(instructor_oriented_at=WHEN)
            _forward()
            [row] = _granted()
            assert (row.actor_id, row.target, row.created_at) == (None, erin, WHEN)
            assert row.payload == {"grant": "instructor", "change": "granted", "backfill": "instructor_oriented_at"}

    def describe_old_kinds():
        def it_rewrites_each_in_place_keeping_actor_and_time():
            erin, admin = _erin(), UserFactory()
            granted = _old_row(Kind.TEACHING_GRANTED, erin, actor=admin, at=WHEN)
            revoked = _old_row(Kind.TEACHING_REVOKED, erin, actor=admin, at=WHEN + timedelta(days=1))
            guide = _old_row(Kind.TOUR_GUIDE_SELF_SERVE, erin, actor=None, at=WHEN + timedelta(days=2))
            _forward()
            rows = {row.pk: row for row in SiteActivity.objects.all()}
            assert set(rows) == {granted.pk, revoked.pk, guide.pk}
            assert [
                (rows[pk].kind, rows[pk].actor_id, rows[pk].payload) for pk in (granted.pk, revoked.pk, guide.pk)
            ] == [
                (
                    Kind.PERMISSION_GRANTED,
                    admin.pk,
                    {"grant": "instructor", "change": "granted", "backfill": "teaching_granted"},
                ),
                (
                    Kind.PERMISSION_REMOVED,
                    admin.pk,
                    {"grant": "instructor", "change": "removed", "backfill": "teaching_revoked"},
                ),
                (
                    Kind.PERMISSION_GRANTED,
                    None,
                    {
                        "grant": "tour_guide",
                        "change": "granted",
                        "self_serve": True,
                        "backfill": "tour_guide_self_serve",
                    },
                ),
            ]
            assert rows[revoked.pk].created_at == WHEN + timedelta(days=1)
            assert rows[guide.pk].line.headline == "Erinvale (Quinn Ashdown) made themselves a Tour Guide"

        def it_folds_the_self_serve_instructor_pair_into_one_row():
            erin = MemberFactory(instructor_oriented_at=WHEN)
            twin = _old_row(Kind.TEACHING_GRANTED, erin, actor=None, at=WHEN + timedelta(milliseconds=50))
            self_serve = _old_row(Kind.INSTRUCTOR_SELF_SERVE, erin, actor=None, at=WHEN + timedelta(milliseconds=53))
            _forward()
            [row] = SiteActivity.objects.all()
            assert row.pk == self_serve.pk
            assert row.payload == {
                "grant": "instructor",
                "change": "granted",
                "self_serve": True,
                "backfill": "instructor_self_serve",
                "folded": True,
            }
            assert not SiteActivity.objects.filter(pk=twin.pk).exists()

        def it_keeps_a_self_serve_row_with_no_twin_as_it_is():
            erin = _erin()
            lone = _old_row(Kind.INSTRUCTOR_SELF_SERVE, erin, actor=None, at=WHEN)
            _forward()
            assert SiteActivity.objects.get(pk=lone.pk).payload.get("folded") is None

    def it_posts_nothing_and_sends_nothing(django_capture_on_commit_callbacks):
        erin = _erin()
        _capability(erin, TOUR_GUIDE, by=None, at=WHEN)
        GuildStaffMembershipFactory(member=erin)
        _old_row(Kind.TEACHING_GRANTED, erin, actor=None, at=WHEN)
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            _forward()
        assert callbacks == []
        assert mail.outbox == []
        assert len(_granted()) == 3

    def it_changes_nothing_on_a_rerun():
        erin = MemberFactory(instructor_oriented_at=WHEN)
        _capability(erin, TOUR_GUIDE, by=None, at=WHEN)
        GuildStaffMembershipFactory(member=erin)
        _old_row(Kind.TEACHING_REVOKED, erin, actor=None, at=WHEN - timedelta(days=1))
        _forward()
        after_first = _state()
        _forward()
        assert _state() == after_first

    def it_reverses_to_the_rows_as_they_were():
        erin, admin = MemberFactory(instructor_oriented_at=WHEN), UserFactory()
        _capability(erin, TOUR_GUIDE, by=admin, at=WHEN)
        GuildStaffMembershipFactory(member=erin)
        live = _capability(_erin(), AdminCapability.Capability.WEBMASTER, by=admin, at=timezone.now())
        permission_grants.log_change(live.member, live.capability, permission_grants.GRANTED, by=admin)
        revoked = _old_row(Kind.TEACHING_REVOKED, erin, actor=admin, at=WHEN - timedelta(days=2))
        _old_row(Kind.TEACHING_GRANTED, erin, actor=None, at=WHEN + timedelta(milliseconds=2))
        self_serve = _old_row(Kind.INSTRUCTOR_SELF_SERVE, erin, actor=None, at=WHEN + timedelta(milliseconds=5))
        live_rows = list(SiteActivity.objects.filter(kind=Kind.PERMISSION_GRANTED).values_list("pk", "payload"))
        _forward()
        _reverse()
        old = SiteActivity.objects.exclude(kind=Kind.PERMISSION_GRANTED)
        assert sorted(old.values_list("kind", "actor_id", "payload", "created_at")) == sorted(
            [
                (Kind.TEACHING_REVOKED, admin.pk, {}, WHEN - timedelta(days=2)),
                (Kind.TEACHING_GRANTED, None, {}, WHEN + timedelta(milliseconds=5)),
                (Kind.INSTRUCTOR_SELF_SERVE, None, {}, WHEN + timedelta(milliseconds=5)),
            ]
        )
        assert {revoked.pk, self_serve.pk} <= set(old.values_list("pk", flat=True))
        assert list(SiteActivity.objects.filter(kind=Kind.PERMISSION_GRANTED).values_list("pk", "payload")) == live_rows
