"""Scheduled class emails (#1724): the composer's When to send, the queued send, and where they are listed."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.db.models.signals import post_save
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from factory.django import mute_signals

from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import ClassOffering, Registration
from core.models import Notification
from hub.forms import AnnouncementComposeForm
from hub.views import _pacific_label
from membership.announcement_tasks import send_scheduled_announcement
from membership.models import SCHEDULED_CLASS_CANCELLED, AlreadySentError, AnnouncementDraft
from tests.membership.factories import AnnouncementDraftFactory, MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

_seq = {"n": 0}


def _instructor(client: Client) -> tuple[User, ClassOffering]:
    """Log in a member who teaches one published class; returns (user, offering)."""
    MembershipPlanFactory()
    user = User.objects.create_user(username="instr", email="instr@x.com", password="p")
    member = user.member
    member.instructor_oriented_at = timezone.now()
    member.instructor_slug = "instr"
    member.save(update_fields=["instructor_oriented_at", "instructor_slug"])
    offering = ClassOfferingFactory(instructor=member, status=ClassOffering.Status.PUBLISHED)
    client.login(username="instr", password="p")
    return user, offering


def _student(offering: ClassOffering, status: str = Registration.Status.CONFIRMED) -> tuple[User, Registration]:
    """A signed in member registered for ``offering``; returns (user, registration)."""
    _seq["n"] += 1
    member = MemberFactory()
    with mute_signals(post_save):
        user = User.objects.create_user(
            username=f"stu{_seq['n']}", email=f"stu{_seq['n']}@x.com", last_login=timezone.now()
        )
    member.user = user
    member.save(update_fields=["user"])
    registration = RegistrationFactory(class_offering=offering, member=member, status=status)
    return user, registration


def _later(hours: int = 24) -> datetime:
    return (timezone.localtime() + timedelta(hours=hours)).replace(second=0, microsecond=0)


def _send_data(offering: ClassOffering, **overrides: str) -> dict[str, str]:
    data = {
        "audience": f"class:{offering.pk}",
        "title": "Before class",
        "body": "<p>Bring an apron. Ask me anything.</p>",
        "discord_channel": "",
        "mention": "none",
        "draft_pk": "",
        "send_email": "on",
        "when": "schedule",
        "send_at": _later().strftime("%Y-%m-%dT%H:%M"),
    }
    data.update(overrides)
    return data


def _scheduled(offering: ClassOffering, author: User, at: datetime | None = None, **fields: Any) -> AnnouncementDraft:
    return AnnouncementDraftFactory(
        author=author,
        audience=AnnouncementDraft.Audience.CLASS,
        class_offering=offering,
        body="<p>See you soon.</p>",
        send_at=at or _later(),
        **fields,
    )


def _toasts(response: HttpResponse) -> list[str]:
    return [str(m) for m in get_messages(response.wsgi_request)]


def describe_the_composer() -> None:
    def it_offers_when_to_send_for_a_class_audience(client: Client) -> None:
        _user, offering = _instructor(client)
        content = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1").content.decode()
        assert "data-compose-when" in content
        assert 'name="when"' in content
        assert 'name="send_at"' in content
        assert "Schedule email" in content
        assert "Yes, schedule it" in content

    def it_reopens_a_scheduled_email_on_schedule_with_its_time(client: Client) -> None:
        user, offering = _instructor(client)
        at = _later(48)
        draft = _scheduled(offering, user, at=at)
        content = client.get(reverse("hub_compose_resume", args=[draft.pk])).content.decode()
        assert "data-compose-draft-scheduled" in content
        assert f'value="{timezone.localtime(at):%Y-%m-%dT%H:%M}"' in content
        assert "when: 'schedule'" in content


def describe_the_form() -> None:
    def _form(offering: ClassOffering, **data: str) -> AnnouncementComposeForm:
        posted = {"audience": f"class:{offering.pk}", "body": "<p>x</p>", "discord_channel": "", "mention": "none"}
        posted.update(data)
        form = AnnouncementComposeForm(posted, editable_classes=[offering])
        form.is_valid()
        return form

    def it_ignores_a_time_for_send_now(client: Client) -> None:
        _user, offering = _instructor(client)
        form = _form(offering, when="now", send_at=_later().strftime("%Y-%m-%dT%H:%M"))
        assert form.is_valid()
        assert form.cleaned_data["send_at"] is None

    def it_ignores_schedule_for_any_audience_but_a_class(client: Client) -> None:
        _user, offering = _instructor(client)
        form = _form(offering, when="now")
        assert form._clean_send_at({"when": "schedule", "send_at": _later()}, "site") is None

    def it_asks_for_a_time_when_schedule_has_none(client: Client) -> None:
        _user, offering = _instructor(client)
        form = _form(offering, when="schedule", send_at="")
        assert form.errors["send_at"] == ["Pick the date and time it should go out."]

    def it_keeps_one_error_for_a_time_that_does_not_parse(client: Client) -> None:
        _user, offering = _instructor(client)
        form = _form(offering, when="schedule", send_at="soon")
        assert len(form.errors["send_at"]) == 1

    def it_refuses_a_time_less_than_five_minutes_away(client: Client) -> None:
        _user, offering = _instructor(client)
        soon = timezone.localtime() + timedelta(minutes=2)
        form = _form(offering, when="schedule", send_at=soon.strftime("%Y-%m-%dT%H:%M"))
        assert form.errors["send_at"] == ["Pick a time at least 5 minutes from now, or send it now."]

    def it_reads_the_time_as_pacific(client: Client) -> None:
        _user, offering = _instructor(client)
        at = _later()
        form = _form(offering, when="schedule", send_at=at.strftime("%Y-%m-%dT%H:%M"))
        assert form.cleaned_data["send_at"] == at
        assert str(timezone.localtime(form.cleaned_data["send_at"]).tzinfo) == "America/Los_Angeles"


def describe_scheduling_from_the_composer() -> None:
    def it_saves_the_time_queues_one_task_and_lands_on_scheduled(client: Client) -> None:
        _user, offering = _instructor(client)
        student, _registration = _student(offering)
        at = _later()
        with patch("core.tasks.enqueue_at_on_commit") as queue:
            response = client.post(reverse("hub_compose_send"), data=_send_data(offering))
        assert response.status_code == 302
        assert response["Location"] == f"{reverse('hub_announcements')}?tab=scheduled"
        draft = AnnouncementDraft.objects.get(class_offering=offering)
        assert draft.send_at == at
        assert draft.sent_at is None
        assert draft.state == AnnouncementDraft.DraftState.SCHEDULED
        queue.assert_called_once_with(send_scheduled_announcement, at, draft.pk, at.isoformat())
        assert _toasts(response) == [f"Email scheduled for {_pacific_label(at)} Pacific."]
        # Nothing went out yet.
        assert not Notification.objects.filter(user=student).exists()

    def it_turns_a_refused_schedule_into_a_message(client: Client) -> None:
        _user, offering = _instructor(client)
        with patch.object(AnnouncementDraft, "schedule", side_effect=ValidationError("Nope.")):
            response = client.post(reverse("hub_compose_send"), data=_send_data(offering))
        draft = AnnouncementDraft.objects.get(class_offering=offering)
        assert response["Location"] == reverse("hub_compose_resume", args=[draft.pk])
        assert _toasts(response) == ["Nope."]

    def it_sends_a_scheduled_email_now_when_edited_to_send_now(client: Client) -> None:
        user, offering = _instructor(client)
        student, _registration = _student(offering)
        draft = _scheduled(offering, user)
        response = client.post(
            reverse("hub_compose_send"), data=_send_data(offering, draft_pk=str(draft.pk), when="now", send_at="")
        )
        assert response.status_code == 302
        draft.refresh_from_db()
        assert draft.sent_at is not None
        assert draft.send_at is None
        assert Notification.objects.filter(user=student, trigger="class_announcement").exists()

    def it_moves_a_scheduled_email_to_a_new_time(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user, at=_later(24))
        new_at = _later(72)
        with patch("core.tasks.enqueue_at_on_commit") as queue:
            client.post(
                reverse("hub_compose_send"),
                data=_send_data(offering, draft_pk=str(draft.pk), send_at=new_at.strftime("%Y-%m-%dT%H:%M")),
            )
        draft.refresh_from_db()
        assert draft.send_at == new_at
        queue.assert_called_once_with(send_scheduled_announcement, new_at, draft.pk, new_at.isoformat())


def describe_save_draft() -> None:
    def it_says_a_saved_scheduled_email_is_no_longer_scheduled(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        response = client.post(reverse("hub_compose_save_draft"), data=_send_data(offering, draft_pk=str(draft.pk)))
        draft.refresh_from_db()
        assert draft.send_at is None
        assert "It is not scheduled until you press Schedule email." in response["HX-Trigger"]

    def it_says_a_fresh_save_with_schedule_chosen_is_not_scheduled(client: Client) -> None:
        _user, offering = _instructor(client)
        response = client.post(reverse("hub_compose_save_draft"), data=_send_data(offering))
        assert AnnouncementDraft.objects.get(class_offering=offering).send_at is None
        assert "It is not scheduled until you press Schedule email." in response["HX-Trigger"]

    def it_keeps_the_plain_toast_for_send_now(client: Client) -> None:
        _user, offering = _instructor(client)
        response = client.post(reverse("hub_compose_save_draft"), data=_send_data(offering, when="now"))
        assert "Draft saved." in response["HX-Trigger"]
        assert "not scheduled" not in response["HX-Trigger"]

    def it_passes_a_refusal_through(client: Client) -> None:
        _user, offering = _instructor(client)
        response = client.post(reverse("hub_compose_save_draft"), data=_send_data(offering, draft_pk="999999"))
        assert response.status_code == 404


def describe_the_model() -> None:
    def it_refuses_to_schedule_anything_but_a_class_email(client: Client) -> None:
        user, _offering = _instructor(client)
        draft = AnnouncementDraftFactory(author=user, audience=AnnouncementDraft.Audience.SITE)
        with pytest.raises(ValidationError):
            draft.schedule(_later())

    def it_refuses_to_schedule_a_poll(client: Client) -> None:
        user, offering = _instructor(client)
        draft = AnnouncementDraftFactory(
            author=user,
            audience=AnnouncementDraft.Audience.CLASS,
            class_offering=offering,
            kind=AnnouncementDraft.Kind.POLL,
        )
        with pytest.raises(ValidationError):
            draft.schedule(_later())

    def it_refuses_a_time_too_soon(client: Client) -> None:
        user, offering = _instructor(client)
        draft = AnnouncementDraftFactory(
            author=user, audience=AnnouncementDraft.Audience.CLASS, class_offering=offering, body="<p>x</p>"
        )
        with pytest.raises(ValidationError):
            draft.schedule(timezone.now() + timedelta(minutes=1))

    def it_refuses_to_schedule_a_sent_email(client: Client) -> None:
        user, offering = _instructor(client)
        draft = AnnouncementDraftFactory(
            author=user,
            audience=AnnouncementDraft.Audience.CLASS,
            class_offering=offering,
            body="<p>x</p>",
            sent_at=timezone.now(),
        )
        with pytest.raises(AlreadySentError):
            draft.schedule(_later())

    def it_splits_drafts_from_scheduled(client: Client) -> None:
        user, offering = _instructor(client)
        plain = AnnouncementDraftFactory(
            author=user, audience=AnnouncementDraft.Audience.CLASS, class_offering=offering
        )
        later = _scheduled(offering, user, at=_later(48))
        sooner = _scheduled(offering, user, at=_later(24))
        assert list(AnnouncementDraft.objects.drafts()) == [plain]
        assert list(AnnouncementDraft.objects.scheduled()) == [sooner, later]

    def it_counts_a_scheduled_email_as_the_twin_of_its_repeat(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        twin = AnnouncementDraft.objects.recent_twin(
            author=user,
            audience=AnnouncementDraft.Audience.CLASS,
            guild=None,
            class_offering=offering,
            body=draft.body,
            recipient_selection={},
            added_recipients={},
        )
        assert twin == draft


def describe_the_scheduled_send() -> None:
    def it_sends_to_whoever_is_registered_at_send_time(client: Client) -> None:
        user, offering = _instructor(client)
        cancelled, registration = _student(offering)
        draft = _scheduled(offering, user)
        late, _late_registration = _student(offering)
        registration.status = Registration.Status.CANCELLED
        registration.save(update_fields=["status"])

        send_scheduled_announcement.call(draft.pk, draft.send_at.isoformat())

        draft.refresh_from_db()
        assert draft.state == AnnouncementDraft.DraftState.SENT
        assert Notification.objects.filter(user=late, trigger="class_announcement").exists()
        assert not Notification.objects.filter(user=cancelled).exists()

    def it_drops_a_chosen_person_who_cancelled_and_keeps_one_who_was_added(
        client: Client, mailoutbox: list[Any]
    ) -> None:
        user, offering = _instructor(client)
        stays, _stays_registration = _student(offering)
        leaves, leaves_registration = _student(offering)
        guest = RegistrationFactory(class_offering=offering, email="Guest@Example.com")
        added = MemberFactory()
        with mute_signals(post_save):
            added_user = User.objects.create_user(username="added", email="added@x.com", last_login=timezone.now())
        added.user = added_user
        added.save(update_fields=["user"])
        draft = _scheduled(
            offering,
            user,
            recipient_selection={
                "users": [stays.pk, leaves.pk, added_user.pk],
                "custom": ["guest@example.com", "friend@example.com"],
            },
        )
        leaves_registration.status = Registration.Status.CANCELLED
        leaves_registration.save(update_fields=["status"])
        guest.status = Registration.Status.CANCELLED
        guest.save(update_fields=["status"])

        user_ids, emails = draft._class_recipients()

        assert user_ids == {stays.pk, added_user.pk}
        assert emails == ["friend@example.com"]

    def it_sends_nothing_for_a_deleted_email() -> None:
        send_scheduled_announcement.call(999999, _later().isoformat())

    def it_sends_nothing_twice(client: Client) -> None:
        user, offering = _instructor(client)
        student, _registration = _student(offering)
        draft = _scheduled(offering, user)
        assert draft.send_scheduled(draft.send_at.isoformat()) is True
        assert draft.send_scheduled(draft.send_at.isoformat()) is False
        assert Notification.objects.filter(user=student, trigger="class_announcement").count() == 1

    def it_sends_nothing_when_the_time_moved(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user, at=_later(48))
        assert draft.send_scheduled(_later(24).isoformat()) is False
        draft.refresh_from_db()
        assert draft.sent_at is None
        assert draft.state == AnnouncementDraft.DraftState.SCHEDULED

    def it_sends_nothing_for_an_email_taken_back_to_a_draft(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        at = draft.send_at.isoformat()
        AnnouncementDraft.objects.filter(pk=draft.pk).update(send_at=None)
        assert draft.send_scheduled(at) is False

    def it_returns_a_cancelled_class_email_to_drafts_with_why(client: Client) -> None:
        user, offering = _instructor(client)
        student, _registration = _student(offering)
        draft = _scheduled(offering, user)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        assert draft.send_scheduled(draft.send_at.isoformat()) is False
        draft.refresh_from_db()
        assert draft.sent_at is None
        assert draft.send_at is None
        assert draft.state == AnnouncementDraft.DraftState.COULD_NOT_SEND
        assert draft.send_error == SCHEDULED_CLASS_CANCELLED
        assert not Notification.objects.filter(user=student).exists()

    def it_returns_a_failed_send_to_drafts_and_raises(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        with patch.object(AnnouncementDraft, "send", side_effect=RuntimeError("Resend is down")):
            with pytest.raises(RuntimeError):
                draft.send_scheduled(draft.send_at.isoformat())
        draft.refresh_from_db()
        assert draft.sent_at is None
        assert draft.send_at is None
        assert draft.send_error == "Resend is down"
        assert draft.send_attempts == 0


def describe_email_members() -> None:
    def it_lists_scheduled_emails_on_their_own_tab(client: Client) -> None:
        user, offering = _instructor(client)
        AnnouncementDraftFactory(author=user, audience=AnnouncementDraft.Audience.CLASS, class_offering=offering)
        draft = _scheduled(offering, user, title="Bring an apron")
        content = client.get(f"{reverse('hub_announcements')}?tab=scheduled").content.decode()
        assert f'data-announcement-row="{draft.pk}"' in content
        assert 'data-announcements-count="scheduled">1<' in content
        assert 'data-announcements-count="drafts">1<' in content
        assert "Delete this scheduled email?" in content
        assert f"{timezone.localtime(draft.send_at):%a, %b %-d}" in content

    def it_keeps_scheduled_emails_off_drafts(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        content = client.get(reverse("hub_announcements")).content.decode()
        assert f'data-announcement-row="{draft.pk}"' not in content

    def it_says_when_nothing_is_scheduled(client: Client) -> None:
        _instructor(client)
        AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.SITE)
        client.logout()
        User.objects.create_superuser(username="adm", email="adm@x.com", password="p")
        client.login(username="adm", password="p")
        content = client.get(f"{reverse('hub_announcements')}?tab=scheduled").content.decode()
        assert 'data-announcements-empty="scheduled"' in content

    def it_counts_scheduled_on_the_polls_tab(client: Client) -> None:
        user, offering = _instructor(client)
        _scheduled(offering, user)
        content = client.get(f"{reverse('hub_announcements')}?tab=polls").content.decode()
        assert 'data-announcements-count="scheduled">1<' in content

    def it_counts_scheduled_on_the_mailing_lists_tab(client: Client) -> None:
        user, offering = _instructor(client)
        _scheduled(offering, user)
        content = client.get(f"{reverse('hub_announcements')}?tab=mailing-lists").content.decode()
        assert 'data-announcements-count="scheduled">1<' in content


def describe_delete() -> None:
    def it_deletes_a_scheduled_email_and_says_it_will_not_send(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        response = client.post(reverse("hub_compose_delete_draft", args=[draft.pk]))
        assert not AnnouncementDraft.objects.filter(pk=draft.pk).exists()
        assert response["Location"] == f"{reverse('hub_announcements')}?tab=scheduled"
        assert _toasts(response) == ["Scheduled email deleted. It will not be sent."]

    def it_lands_back_on_the_page_it_was_deleted_from(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        back = reverse("classes:teach_class_registrations", args=[offering.pk])
        response = client.post(reverse("hub_compose_delete_draft", args=[draft.pk]), data={"next": back})
        assert response["Location"] == back

    def it_ignores_a_next_off_the_site(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        response = client.post(
            reverse("hub_compose_delete_draft", args=[draft.pk]), data={"next": "https://evil.example/"}
        )
        assert response["Location"] == f"{reverse('hub_announcements')}?tab=scheduled"


def describe_the_registrations_tab() -> None:
    def it_lists_the_class_scheduled_emails_with_edit_and_delete(client: Client) -> None:
        user, offering = _instructor(client)
        _student(offering)
        draft = _scheduled(offering, user, title="Bring an apron")
        other = ClassOfferingFactory(instructor=user.member, status=ClassOffering.Status.PUBLISHED)
        elsewhere = _scheduled(other, user)
        content = client.get(reverse("classes:teach_class_registrations", args=[offering.pk])).content.decode()
        assert f'data-class-scheduled-email="{draft.pk}"' in content
        assert f'data-class-scheduled-email="{elsewhere.pk}"' not in content
        assert reverse("hub_compose_resume", args=[draft.pk]) in content
        assert "Delete this scheduled email?" in content

    def it_shows_no_list_with_nothing_scheduled(client: Client) -> None:
        _user, offering = _instructor(client)
        _student(offering)
        content = client.get(reverse("classes:teach_class_registrations", args=[offering.pk])).content.decode()
        assert "data-class-scheduled-emails" not in content


def describe_an_email_sending_right_now() -> None:
    """The task commits an in flight mark before its fan-out; the composer refuses to undo or repeat it."""

    def _sending(offering: ClassOffering, author: User) -> AnnouncementDraft:
        draft = _scheduled(offering, author)
        AnnouncementDraft.objects.filter(pk=draft.pk).update(send_attempts=1, updated_at=timezone.now())
        draft.refresh_from_db()
        return draft

    def it_marks_the_row_in_flight_before_it_sends(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _scheduled(offering, user)
        seen: list[bool] = []
        real_send = AnnouncementDraft.send

        def watching(self: AnnouncementDraft) -> tuple[int, int]:
            seen.append(AnnouncementDraft.objects.get(pk=self.pk).sending_in_request)
            return real_send(self)

        with patch.object(AnnouncementDraft, "send", watching):
            assert draft.send_scheduled(draft.send_at.isoformat()) is True
        assert seen == [True]

    def it_sends_nothing_from_a_second_run(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _sending(offering, user)
        with patch.object(AnnouncementDraft, "send") as send:
            assert draft.send_scheduled(draft.send_at.isoformat()) is False
        send.assert_not_called()

    def it_refuses_send_now(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _sending(offering, user)
        with patch.object(AnnouncementDraft, "send") as send:
            client.post(
                reverse("hub_compose_send"),
                data=_send_data(offering, draft_pk=str(draft.pk), when="now", send_at=""),
            )
        send.assert_not_called()
        draft.refresh_from_db()
        assert draft.send_at is not None

    def it_refuses_save_draft(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _sending(offering, user)
        response = client.post(reverse("hub_compose_save_draft"), data=_send_data(offering, draft_pk=str(draft.pk)))
        assert response.status_code == 409
        assert "sending right now" in response["HX-Trigger"]
        draft.refresh_from_db()
        assert draft.send_at is not None
        assert draft.send_attempts == 1

    def it_refuses_delete(client: Client) -> None:
        user, offering = _instructor(client)
        draft = _sending(offering, user)
        response = client.post(reverse("hub_compose_delete_draft", args=[draft.pk]))
        assert AnnouncementDraft.objects.filter(pk=draft.pk).exists()
        assert response["Location"] == f"{reverse('hub_announcements')}?tab=sent"
