"""The list gets one copy of a newsletter, however slow Mailchimp is to answer (#1867). Mailchimp is faked."""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.integrations import mailchimp
from membership.models import Member
from social import month_builds, newsletter
from social.models import MonthBuild, Newsletter
from social.render import newsletter as render
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in
from tests.social.month_builds_spec import Kind, _build_url
from tests.social.newsletter_spec import _Mailchimp, _manager, _month, _publish

pytestmark = pytest.mark.django_db

State = mailchimp.CampaignState
Status = Newsletter.Status


@pytest.fixture
def chimp(monkeypatch: Any) -> _Mailchimp:
    return _Mailchimp().install(monkeypatch)


def _tested(chimp: _Mailchimp) -> tuple[Newsletter, Member]:
    letter, member = Newsletter.objects.create(month=_month(), html="<html>v1</html>", class_count=1), _manager()
    newsletter.send_test(letter, member)
    return letter, member


def _unanswered(chimp: _Mailchimp, state: State) -> tuple[Newsletter, Member]:
    """A tested newsletter whose send Mailchimp never answered, the campaign standing at ``state``."""
    letter, member = _tested(chimp)
    chimp.answer, chimp.after_send = None, state
    return letter, member


def _pressed_a_while_ago(letter: Newsletter) -> Newsletter:
    Newsletter.objects.filter(pk=letter.pk).update(sent_at=timezone.now() - datetime.timedelta(minutes=6))
    return Newsletter.objects.get(pk=letter.pk)


def describe_a_send_mailchimp_did_not_answer():
    def it_is_marked_sent_when_mailchimp_says_it_went_out(chimp):
        letter, member = _unanswered(chimp, State.OUT)

        newsletter.send(letter, member)

        letter.refresh_from_db()
        assert (letter.status, letter.sent_by) == (Status.SENT, member) and letter.sent_at

    @pytest.mark.parametrize("state", [State.UNKNOWN, State.DRAFT, State.GONE])
    def it_stays_sending_and_never_says_nothing_went_out_while_it_cannot_know(chimp, state):
        letter, member = _unanswered(chimp, state)

        with pytest.raises(newsletter.NewsletterError, match="may be on its way"):
            newsletter.send(letter, member)

        letter.refresh_from_db()
        assert letter.status == Status.SENDING
        drafts = len(chimp.drafts)
        for again in (newsletter.send, newsletter.send_test):
            with pytest.raises(newsletter.NewsletterError, match="already being sent"):
                again(letter, member)
        assert chimp.sent == ["c1"] and len(chimp.drafts) == drafts

    def it_is_settled_by_checking_again(chimp):
        letter, member = _unanswered(chimp, State.UNKNOWN)
        with pytest.raises(newsletter.NewsletterError):
            newsletter.send(letter, member)

        chimp.state = State.OUT
        newsletter.check(letter)

        letter.refresh_from_db()
        assert (letter.status, letter.sent_by) == (Status.SENT, member)
        with pytest.raises(newsletter.NewsletterError, match="isn't being sent"):
            newsletter.check(letter)

    def it_goes_back_to_draft_once_mailchimp_still_holds_a_draft_minutes_later(chimp):
        letter, member = _unanswered(chimp, State.DRAFT)
        with pytest.raises(newsletter.NewsletterError):
            newsletter.send(letter, member)

        letter = _pressed_a_while_ago(letter)
        with pytest.raises(newsletter.NewsletterError, match="Nothing went out"):
            newsletter.check(letter)

        letter.refresh_from_db()
        assert (letter.status, letter.sent_at, letter.sent_by) == (Status.DRAFT, None, None)
        assert letter.tested_as_built  # the same version can go straight out


def describe_one_campaign_per_newsletter():
    def it_marks_it_sent_rather_than_making_another_when_the_first_went_out(chimp):
        # Sent from Mailchimp itself, or by a send that landed long after it was given up on.
        for action in (newsletter.send, newsletter.send_test):
            Newsletter.objects.all().delete()
            chimp.state = State.DRAFT
            letter, member = _tested(chimp)
            chimp.state, drafts = State.OUT, len(chimp.drafts)

            with pytest.raises(newsletter.NewsletterError, match="already went out"):
                action(letter, member)

            letter.refresh_from_db()
            assert letter.status == Status.SENT and letter.sent_at
            assert chimp.sent == [] and len(chimp.drafts) == drafts

    def it_makes_nothing_while_mailchimp_cannot_say(chimp):
        letter, member = _tested(chimp)
        chimp.state, drafts = State.UNKNOWN, len(chimp.drafts)

        for action in (newsletter.send, newsletter.send_test):
            with pytest.raises(newsletter.NewsletterError, match="nothing was sent"):
                action(letter, member)

        letter.refresh_from_db()
        assert letter.status == Status.DRAFT and chimp.sent == [] and len(chimp.drafts) == drafts

    def it_makes_a_new_one_only_when_the_old_was_deleted_in_mailchimp(chimp, monkeypatch):
        letter, member = _tested(chimp)
        chimp.state = State.GONE
        asked: list[str] = []
        monkeypatch.setattr(mailchimp, "save_campaign_draft", lambda c, d, cid="": asked.append(cid) or "c2")

        newsletter.send_test(letter, member)

        assert asked == [""] and Newsletter.objects.get().mailchimp_campaign_id == "c2"


def describe_two_presses_at_once():
    def it_refuses_the_second_from_a_page_that_still_shows_a_draft(chimp):
        letter, member = _tested(chimp)
        stale = Newsletter.objects.get(pk=letter.pk)
        newsletter.send(letter, member)

        with pytest.raises(newsletter.NewsletterError, match="already gone out"):
            newsletter.send(stale, member)
        assert chimp.sent == ["c1"]

    def it_is_marked_sending_before_mailchimp_is_asked_for_anything(chimp, monkeypatch):
        letter, member = _tested(chimp)
        seen: list[str] = []
        monkeypatch.setattr(
            mailchimp, "campaign_state", lambda c, cid: seen.append(Newsletter.objects.get().status) or State.DRAFT
        )

        newsletter.send(letter, member)

        assert seen == [Status.SENDING]

    @pytest.mark.postgres_only
    def it_locks_the_row_to_claim_it(chimp):
        letter, member = _tested(chimp)

        with CaptureQueriesContext(
            connection,
        ) as queries:
            newsletter.send(letter, member)

        assert any("FOR UPDATE" in q["sql"] and "social_newsletter" in q["sql"] for q in queries)


def describe_a_build_meanwhile():
    def it_is_not_asked_for_while_the_newsletter_is_being_sent(monkeypatch):
        month = _month()
        asked: list[Any] = []
        monkeypatch.setattr("core.tasks.enqueue_in_transaction", lambda *args: asked.append(args))
        letter = Newsletter.objects.create(month=month, status=Status.SENDING, sent_at=timezone.now())

        assert MonthBuild.request(Kind.NEWSLETTER, month) is False
        assert MonthBuild.request(Kind.CATALOG, month) is True  # the catalog goes to Instagram, not the list
        Newsletter.objects.filter(pk=letter.pk).update(status=Status.DRAFT)
        assert MonthBuild.request(Kind.NEWSLETTER, month) is True
        assert [args[1] for args in asked] == [Kind.CATALOG, Kind.NEWSLETTER]

    def it_does_not_count_as_built_when_one_already_queued_finds_it_being_sent():
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")
        Newsletter.objects.create(month=month, html="<html>v1</html>", status=Status.SENDING, sent_at=timezone.now())

        assert month_builds.build(Kind.NEWSLETTER, month.year, month.month) == "being sent now"

        record = MonthBuild.objects.get()
        assert (record.built_at, record.fingerprint) == (None, "") and "being sent" in record.error
        assert Newsletter.objects.get().html == "<html>v1</html>"

    def it_does_not_blank_an_email_sent_while_its_month_was_found_empty(monkeypatch):
        month = _month()
        Newsletter.objects.create(month=month, html="<html>v1</html>")

        def sent_meanwhile(*args: Any) -> list[Any]:
            Newsletter.objects.update(status=Status.SENDING, sent_at=timezone.now())
            return []

        monkeypatch.setattr(newsletter, "chapters_for", sent_meanwhile)

        assert newsletter.build(month.year, month.month) == "sent meanwhile"
        assert Newsletter.objects.get().html == "<html>v1</html>"

    def it_leaves_a_newsletter_being_sent_alone():
        month = _month()
        Newsletter.objects.create(month=month, html="<html>v1</html>", status=Status.SENDING, sent_at=timezone.now())

        assert newsletter.build(month.year, month.month) == "being sent now"

    def it_keeps_the_email_that_went_out_when_it_was_sent_during_the_drawing(monkeypatch):
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")
        Newsletter.objects.create(month=month, html="<html>v1</html>")

        def sent_meanwhile(*args: Any, **kwargs: Any) -> list[Any]:
            Newsletter.objects.update(status=Status.SENDING, sent_at=timezone.now())
            return []

        monkeypatch.setattr(render, "sections", sent_meanwhile)
        monkeypatch.setattr(newsletter, "_backdrop_url", lambda: "https://example.com/paisley.jpg")

        assert newsletter.build(month.year, month.month) == "sent meanwhile"
        assert Newsletter.objects.get().html == "<html>v1</html>"


def describe_the_tab_while_it_is_sending():
    def _sending() -> Newsletter:
        return Newsletter.objects.create(
            month=_month(),
            html="<html>v1</html>",
            status=Status.SENDING,
            sent_at=timezone.now(),
            mailchimp_campaign_id="c1",
        )

    def it_offers_only_check_with_mailchimp_and_says_what_mailchimp_said(chimp):
        letter, client = _sending(), signed_in(_manager())
        page = client.get(f"{reverse('social:newsletter')}?month={letter.month:%Y-%m}").content.decode()
        assert "data-social-newsletter-sending" in page and "data-social-newsletter-check" in page
        for gone in (
            "data-social-newsletter-send ",
            "data-social-newsletter-test",
            _build_url(Kind.NEWSLETTER, letter.month),
        ):
            assert gone not in page

        def press() -> str:
            response = client.post(reverse("social:newsletter_check", args=[letter.pk]))
            return " ".join(str(m) for m in get_messages(response.wsgi_request))

        chimp.state = State.UNKNOWN
        assert "may be on its way" in press()
        chimp.state = State.OUT
        assert "is marked sent" in press()
        assert Newsletter.objects.get().status == Status.SENT

    def it_refuses_a_build_and_says_why(r2):
        letter = _sending()

        response = signed_in(_manager()).post(_build_url(Kind.NEWSLETTER, letter.month))

        assert "is being sent, so it can't be rebuilt" in " ".join(str(m) for m in get_messages(response.wsgi_request))
        assert not MonthBuild.objects.exists()

    def it_lets_only_the_team_check(chimp):
        letter = _sending()
        chimp.state = State.OUT

        response = signed_in(MemberFactory()).post(reverse("social:newsletter_check", args=[letter.pk]))

        assert response.status_code in (302, 403, 404)
        assert Newsletter.objects.get().status == Status.SENDING
