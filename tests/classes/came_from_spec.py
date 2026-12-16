"""The sign-up emails name the piece of marketing that brought each person (Morlock, 2026-12-10)."""

from __future__ import annotations

import datetime
from typing import cast

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from classes import marketing
from classes.emails import emit_instructor_new_registration, send_admin_registration_notification
from classes.factories import ClassOfferingFactory, InstructorFactory, RegistrationFactory, UserFactory
from classes.models import ClassOffering, Registration, RegistrationAnswer, RegistrationQuestion
from social.models import Newsletter
from membership.models import Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db


def _reg(**tags: object) -> Registration:
    return cast("Registration", RegistrationFactory(status="confirmed", amount_paid_cents=14800, **tags))


def _said(reg: Registration, answer: str, prompt: str = "How did you hear about us?") -> Registration:
    question, _ = RegistrationQuestion.objects.get_or_create(prompt=prompt)
    RegistrationAnswer.objects.create(registration=reg, question=question, answer_text=answer)
    return reg


def _admin(email: str) -> Member:
    member = UserFactory(username=email, email=email).member  # type: ignore[attr-defined]
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


def describe_came_from():
    def it_names_the_monthly_catalog_email_by_its_month(db):
        reg = _reg(came_from_source="newsletter", came_from_medium="email", came_from_campaign="dec-catalog")
        assert marketing.came_from(reg) == "December class catalog email"

    def it_says_who_sent_the_catalog_and_when_when_the_portal_sent_it(db):
        sender = MemberFactory(preferred_name="Morlock")
        sent = timezone.make_aware(datetime.datetime(2026, 12, 5, 11, 0))
        Newsletter.objects.create(month=datetime.date(2026, 12, 1), sent_at=sent, sent_by=sender)
        reg = _reg(came_from_source="newsletter", came_from_campaign="dec-catalog")
        assert marketing.came_from(reg) == "December class catalog email (sent Dec 5 by Morlock)"

    def it_names_a_catalog_the_portal_sent_with_no_sender_on_file(db):
        sent = timezone.make_aware(datetime.datetime(2026, 12, 5, 11, 0))
        Newsletter.objects.create(month=datetime.date(2026, 12, 1), sent_at=sent)
        reg = _reg(came_from_source="newsletter", came_from_campaign="dec-catalog")
        assert marketing.came_from(reg) == "December class catalog email (sent Dec 5)"

    def it_names_another_newsletter_by_its_tag(db):
        reg = _reg(came_from_source="newsletter", came_from_campaign="holiday-hours")
        assert marketing.came_from(reg) == "Past Lives newsletter (holiday-hours)"

    def it_names_an_untagged_newsletter_link(db):
        assert marketing.came_from(_reg(came_from_source="newsletter")) == "Past Lives newsletter"

    def it_calls_an_instagram_visit_a_past_lives_post(db):
        reg = _reg(came_from_source="instagram", came_from_medium="social")
        assert marketing.came_from(reg) == "Past Lives Makerspace Instagram post"

    def it_tells_a_boosted_posts_sign_up_button_apart(db):
        reg = _reg(came_from_source="Instagram", came_from_medium="paid", came_from_campaign="start-your-zoo")
        assert marketing.came_from(reg) == "Past Lives Makerspace Instagram ad (boosted post for start your zoo)"

    def it_names_a_boost_with_no_campaign_tag(db):
        reg = _reg(came_from_source="instagram", came_from_medium="boost")
        assert marketing.came_from(reg) == "Past Lives Makerspace Instagram ad (boosted post)"

    def it_names_the_other_channels_plm_tags(db):
        assert marketing.came_from(_reg(came_from_source="nextdoor")) == "Past Lives Makerspace Nextdoor page"

    def it_spells_out_a_tag_it_has_no_name_for(db):
        reg = _reg(came_from_source="flyer", came_from_medium="print", came_from_campaign="cafe-board")
        assert marketing.came_from(reg) == "flyer · print · cafe-board"

    def it_names_a_website_that_sent_them_untagged(db):
        assert marketing.came_from(_reg(came_from_site="google.com")) == "google.com (another website)"

    def it_names_an_untagged_link_on_our_own_website(db):
        assert marketing.came_from(_reg(came_from_site="pastlives.space")) == "pastlives.space (a link with no tag)"

    def it_names_where_on_eventbrite_the_buyer_found_it(db):
        reg = _reg(
            source=Registration.Source.EVENTBRITE, came_from_source="eventbrite", came_from_campaign="ebesessearch"
        )
        assert marketing.came_from(reg) == "Eventbrite listing (Eventbrite's code: ebesessearch)"

    def it_names_an_eventbrite_booking(db):
        reg = _reg(source=Registration.Source.EVENTBRITE)
        assert marketing.came_from(reg) == "Eventbrite listing"

    def it_says_plainly_when_nothing_is_known(db):
        assert marketing.came_from(_reg()) == "not known (no tracked link)"

    def it_names_the_link_on_pastlives_space_they_clicked(db):
        # Registration #665 (2026-12-13): the homepage's tagged link read as a bare "pastlives.space".
        reg = _reg(came_from_source="website", came_from_medium="homepage")
        assert marketing.came_from(reg) == "pastlives.space (homepage link)"

    def it_names_pastlives_space_when_the_link_says_no_more(db):
        assert marketing.came_from(_reg(came_from_source="website")) == "pastlives.space"


def describe_heard_about():
    def it_reads_what_they_answered_on_how_did_you_hear_about_us(db):
        reg = _said(_reg(), "Google Search")
        _said(reg, "Nope", prompt="Any allergies?")
        assert marketing.heard_about(reg) == "Google Search"

    def it_also_knows_the_question_asked_as_how_did_you_find(db):
        assert marketing.heard_about(_said(_reg(), "A friend", prompt="How did you find this class?")) == "A friend"

    def it_is_blank_when_they_left_it_empty(db):
        assert marketing.heard_about(_said(_reg(), "   ")) == ""

    def it_is_blank_when_no_such_question_was_answered(db):
        assert marketing.heard_about(_reg()) == ""

    def it_reads_every_answer_in_one_query(db, django_assert_num_queries):
        # Each answer's question was fetched on its own: one query per answer on every email (bot review, #1690).
        reg = _reg()
        for prompt in ("Shirt size?", "Dietary needs?", "Experience level?"):
            _said(reg, "n/a", prompt=prompt)
        _said(reg, "Google Search")
        reg = Registration.objects.get(pk=reg.pk)
        with django_assert_num_queries(1):
            assert marketing.heard_about(reg) == "Google Search"


def describe_they_said():
    def it_is_their_answer(db):
        assert marketing.they_said(_said(_reg(), "Google Search")) == "Google Search"

    def it_says_so_when_they_gave_none(db):
        assert marketing.they_said(_reg()) == "no answer"


def describe_came_from_by_way_of_pastlives_space():
    def it_names_where_they_were_before_the_website_then_the_link_they_clicked(db):
        reg = _reg(came_from_site="google.com", came_via="website · homepage")
        assert marketing.came_from(reg) == "google.com (another website), then pastlives.space (homepage link)"

    def it_names_a_tagged_first_landing_then_the_website(db):
        reg = _reg(
            came_from_source="instagram", came_from_medium="paid", came_from_campaign="wheel-101", came_via="website"
        )
        assert marketing.came_from(reg) == (
            "Past Lives Makerspace Instagram ad (boosted post for wheel 101), then pastlives.space"
        )

    def it_spells_out_a_way_in_that_is_not_the_website(db):
        reg = _reg(came_from_site="google.com", came_via="partner · button")
        assert marketing.came_from(reg) == "google.com (another website), then partner · button"


def describe_came_from_tally():
    def it_counts_confirmed_sign_ups_from_the_same_piece_and_what_they_paid(db):
        tags = {"came_from_source": "newsletter", "came_from_medium": "email", "came_from_campaign": "dec-catalog"}
        _reg(**tags)
        _reg(**{**tags, "came_from_campaign": "nov-catalog"})
        RegistrationFactory(status="cancelled", amount_paid_cents=14800, **tags)
        this_one = _reg(**tags)
        assert marketing.came_from_tally(this_one) == (2, 29600)

    def it_counts_the_sign_up_itself_before_its_payment_confirms(db):
        reg = RegistrationFactory(status="pending", amount_paid_cents=0, came_from_source="instagram")
        assert marketing.came_from_tally(reg) == (1, 0)

    def it_groups_untagged_visits_by_the_website_that_sent_them(db):
        _reg(came_from_site="google.com")
        _reg(came_from_site="bing.com")
        assert marketing.came_from_tally(_reg(came_from_site="google.com")) == (2, 29600)

    def it_has_nothing_to_count_when_nothing_is_known(db):
        assert marketing.came_from_tally(_reg()) is None


def describe_the_sign_up_emails():
    def it_tells_the_admins_the_piece_and_how_it_is_doing(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")
        tags = {"came_from_source": "newsletter", "came_from_medium": "email", "came_from_campaign": "dec-catalog"}
        _reg(**tags)
        reg = _reg(**tags)

        send_admin_registration_notification(reg)

        body = mail.outbox[-1].body
        assert "Paid: $148.00\nCame from (tracking): December class catalog email\n" in body
        assert "Sign-ups from it so far: 2 ($296.00 paid)\nThey said: no answer\nCapacity:" in body

    def it_leaves_out_the_running_total_when_nothing_is_known(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")

        send_admin_registration_notification(_reg())

        body = mail.outbox[-1].body
        assert "Came from (tracking): not known (no tracked link)\nThey said: no answer\nCapacity:" in body
        assert "so far" not in body

    def it_tells_the_admins_what_they_said_next_to_the_source(db, settings):
        # Registration #665 (2026-12-13): "Google Search" was saved but the email never said so.
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")
        reg = _said(_reg(came_from_source="website", came_from_medium="homepage"), "Google Search")

        send_admin_registration_notification(reg)

        body = mail.outbox[-1].body
        assert "Came from (tracking): pastlives.space (homepage link)\nSign-ups from it so far:" in body
        assert "\nThey said: Google Search\nCapacity:" in body

    def it_tells_the_instructor_what_they_said_next_to_the_source(db):
        instructor = InstructorFactory(user=UserFactory(email="teach@example.com"))
        offering = ClassOfferingFactory(instructor=instructor, status=ClassOffering.Status.PUBLISHED)
        reg = _said(_reg(class_offering=offering), "Google Search")

        emit_instructor_new_registration(reg)

        (msg,) = mail.outbox
        assert "Came from (tracking): not known (no tracked link)\nThey said: Google Search\n" in msg.body
        assert "They said</span><br>" in msg.alternatives[0][0]
        assert "Google Search</span>" in msg.alternatives[0][0]

    def it_tells_the_instructor_the_piece_but_not_every_classes_total(db):
        instructor = InstructorFactory(user=UserFactory(email="teach@example.com"))
        offering = ClassOfferingFactory(instructor=instructor, status=ClassOffering.Status.PUBLISHED)
        reg = _reg(class_offering=offering, came_from_source="instagram")

        emit_instructor_new_registration(reg)

        (msg,) = mail.outbox
        assert "Came from (tracking): Past Lives Makerspace Instagram post" in msg.body
        assert "so far" not in msg.body
        html = msg.alternatives[0][0]
        assert "Came from (tracking)</span><br>" in html
        assert "Past Lives Makerspace Instagram post</span>" in html


def describe_the_registration_page():
    def it_shows_where_they_came_from_and_what_they_said(admin_user, client, db):
        reg = _said(_reg(came_from_source="website", came_from_medium="homepage"), "Google Search")
        client.force_login(admin_user)

        response = client.get(reverse("classes:admin_registration_detail", kwargs={"pk": reg.pk}))

        assert response.status_code == 200
        html = response.content.decode()
        assert "Came from (tracking)</td>" in html
        assert "pastlives.space (homepage link)</td>" in html
        assert "They said</td>" in html
        assert "Google Search</td>" in html
