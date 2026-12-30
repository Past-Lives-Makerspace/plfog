"""BDD specs for registration notification emails (instructor + admin)."""

from __future__ import annotations

from django.core import mail

from classes.emails import emit_instructor_new_registration, send_admin_registration_notification
from classes.factories import ClassOfferingFactory, InstructorFactory, RegistrationFactory, UserFactory
from classes.models import ClassOffering
from core.events.registry import Channel
from core.events.scheduler import flush_digests
from core.models import EventDelivery, Notification, NotificationPreference, TransactionalEmailLog
from membership.models import Member
from tests.core.events.digest_support import next_8am


def describe_emit_instructor_new_registration():
    def it_emails_the_instructor_with_registration_details(db):
        user = UserFactory(email="teach@example.com")
        instructor = InstructorFactory(user=user, full_legal_name="Ms. Paint")
        offering = ClassOfferingFactory(
            instructor=instructor, title="Watercolors 101", capacity=8, status=ClassOffering.Status.PUBLISHED
        )
        registration = RegistrationFactory(
            class_offering=offering,
            first_name="Sam",
            last_name="Park",
            email="sam@example.com",
            amount_paid_cents=5000,
            status="confirmed",
        )

        emit_instructor_new_registration(registration)

        # Exactly one notice email — no second generic email from a separate dispatch.
        assert len(mail.outbox) == 1
        msg = mail.outbox[0]
        assert msg.to == ["teach@example.com"]
        assert "Sam Park" in msg.subject
        assert "Watercolors 101" in msg.subject
        assert "$50.00" in msg.body
        assert "1/8" in msg.body
        # And exactly one in-app row for the instructor.
        assert Notification.objects.filter(trigger="instructor_new_registration", user=user).count() == 1

    def it_skips_when_instructor_has_no_email(db):
        user = UserFactory(email="")
        instructor = InstructorFactory(user=user)
        offering = ClassOfferingFactory(instructor=instructor, status=ClassOffering.Status.PUBLISHED)
        registration = RegistrationFactory(class_offering=offering)

        emit_instructor_new_registration(registration)

        assert len(mail.outbox) == 0

    def it_reaches_every_instructor_once(db):
        # #686: one email at each instructor's own address and one bell row each, the payee no different.
        first_user = UserFactory(email="alex@example.com")
        second_user = UserFactory(email="jenelle@example.com")
        first = InstructorFactory(user=first_user, full_legal_name="Alex Eason")
        second = InstructorFactory(user=second_user, full_legal_name="Jenelle Giordano")
        offering = ClassOfferingFactory(
            instructor=first, instructors=[first, second], status=ClassOffering.Status.PUBLISHED
        )
        registration = RegistrationFactory(
            class_offering=offering, first_name="Sam", last_name="Park", status="confirmed"
        )

        emit_instructor_new_registration(registration)

        assert sorted(addr for m in mail.outbox for addr in m.to) == ["alex@example.com", "jenelle@example.com"]
        assert len(mail.outbox) == 2
        for user in (first_user, second_user):
            assert Notification.objects.filter(trigger="instructor_new_registration", user=user).count() == 1

    def it_still_reaches_the_rest_when_one_instructor_has_no_email(db):
        first = InstructorFactory(user=UserFactory(email="alex@example.com"))
        second = InstructorFactory(user=UserFactory(email=""))
        offering = ClassOfferingFactory(
            instructor=first, instructors=[first, second], status=ClassOffering.Status.PUBLISHED
        )
        registration = RegistrationFactory(class_offering=offering)

        emit_instructor_new_registration(registration)

        assert [m.to for m in mail.outbox] == [["alex@example.com"]]


def _admin(email: str) -> Member:
    """An Admin with a login: the admin copy reaches only people who hold switches."""
    member = UserFactory(username=email, email=email).member  # type: ignore[attr-defined]
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


def _admin_copies(address: str) -> list:
    """The Admins' instant copy addressed to ``address``: the one whose footer names the admin alert switch."""
    return [m for m in mail.outbox if m.to == [address] and "class registration alerts are on" in m.body]


def describe_send_admin_registration_notification():
    """Felix made this instant again on 2026-11-17, after #894 part 4 put it in the 8 AM digest."""

    def it_emails_every_admin_one_copy_at_once(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin1@example.com")
        _admin("admin2@example.com")
        offering = ClassOfferingFactory(title="Pottery Basics", capacity=6, status=ClassOffering.Status.PUBLISHED)
        registration = RegistrationFactory(
            class_offering=offering,
            first_name="Alex",
            last_name="Doe",
            email="alex@example.com",
            amount_paid_cents=8000,
            status="confirmed",
        )

        send_admin_registration_notification(registration)

        # One email per Admin, each at their own address, before any morning email.
        for address in ("admin1@example.com", "admin2@example.com"):
            (msg,) = _admin_copies(address)
            assert msg.subject.startswith("New Registration! Pottery Basics · ")
            assert "Alex Doe" in msg.body
            assert "alex@example.com" in msg.body
            assert "$80.00" in msg.body
            assert offering.instructor_names in msg.body
            assert "5 of 6 left" in msg.body
            assert f"/classes/{offering.slug}/" in msg.body
        assert len(mail.outbox) == 2

    def it_logs_the_send_and_queues_nothing_for_the_morning(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        admin = _admin("logadmin@example.com")

        send_admin_registration_notification(RegistrationFactory())

        assert TransactionalEmailLog.objects.filter(trigger_kind="class_registration_admin_notice").count() == 1
        assert not EventDelivery.objects.filter(
            event_key="class_registration_admin_notice", channel=Channel.DIGEST.value
        ).exists()
        assert not Notification.objects.filter(user=admin.user).exists()
        # And the 8 AM email has nothing of it to send.
        mail.outbox = []
        flush_digests(next_8am())
        assert mail.outbox == []

    def it_sends_a_re_sent_registration_once(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")
        registration = RegistrationFactory(first_name="Alex", last_name="Doe", status="confirmed")

        send_admin_registration_notification(registration)
        send_admin_registration_notification(registration)

        assert len(_admin_copies("admin@example.com")) == 1

    def it_sends_registrations_in_two_classes_two_emails(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")
        for title in ("Pottery Basics", "Intro to Forging"):
            offering = ClassOfferingFactory(title=title, status=ClassOffering.Status.PUBLISHED)
            registration = RegistrationFactory(
                class_offering=offering, first_name="Alex", last_name="Doe", status="confirmed"
            )
            send_admin_registration_notification(registration)

        subjects = sorted(m.subject for m in _admin_copies("admin@example.com"))
        assert len(subjects) == 2
        assert "Intro to Forging" in subjects[0]
        assert "Pottery Basics" in subjects[1]

    def it_reaches_a_configured_address_only_when_it_has_an_account(db, settings):
        UserFactory(username="cfg@example.com", email="cfg@example.com")
        settings.CLASS_ADMIN_NOTIFY_EMAILS = "cfg@example.com, nobody@example.com"

        send_admin_registration_notification(RegistrationFactory())

        assert {addr for m in mail.outbox for addr in m.to} == {"cfg@example.com"}

    def describe_the_email_switch():
        def it_sends_no_copy_to_an_admin_who_switched_it_off(db, settings):
            settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
            quiet = _admin("quietadmin@example.com")
            NotificationPreference.objects.create(
                user=quiet.user, event_key="class_registration_admin_notice", channel="email", enabled=False
            )
            _admin("loudadmin@example.com")

            send_admin_registration_notification(RegistrationFactory())

            assert _admin_copies("quietadmin@example.com") == []
            assert len(_admin_copies("loudadmin@example.com")) == 1

        def it_leaves_the_instructors_own_notice_alone(db, settings):
            # The instructor's notice is a different event with its own switch: an Admin
            # switching off their copy never silences the instructor.
            settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
            quiet = _admin("quietadmin2@example.com")
            NotificationPreference.objects.create(
                user=quiet.user, event_key="class_registration_admin_notice", channel="email", enabled=False
            )
            instructor = InstructorFactory(user=UserFactory(email="teach2@example.com"))
            offering = ClassOfferingFactory(instructor=instructor, status=ClassOffering.Status.PUBLISHED)
            registration = RegistrationFactory(class_offering=offering, status="confirmed")

            emit_instructor_new_registration(registration)
            send_admin_registration_notification(registration)

            assert [m.to for m in mail.outbox] == [["teach2@example.com"]]

    def it_counts_capacity_the_way_every_other_surface_does(db, settings):
        """The admin email goes out one line after the instructor's, about the same signup.

        Counting every row ever written had the two disagree by four in the same instant.
        """
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")
        offering = ClassOfferingFactory(capacity=6, status=ClassOffering.Status.PUBLISHED)
        for _ in range(4):
            RegistrationFactory(class_offering=offering, status="cancelled")
        newest = RegistrationFactory(class_offering=offering, status="confirmed")

        send_admin_registration_notification(newest)

        body = "\n".join(m.body for m in mail.outbox)
        assert "5 of 6 left" in body
        assert "1 of 6 left" not in body

    def it_agrees_with_the_instructor_email_about_the_same_signup(db, settings):
        """Both go out from the same two lines (classes/views.py and webhook_handlers.py).

        The admin half counted every row ever written, so on a class with four cancelled
        signups the instructor was told 1/6 and the admins 5/6 about one registration.
        """
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")
        user = UserFactory(email="teach@example.com")
        instructor = InstructorFactory(user=user)
        offering = ClassOfferingFactory(instructor=instructor, capacity=6, status=ClassOffering.Status.PUBLISHED)
        for _ in range(4):
            RegistrationFactory(class_offering=offering, status="cancelled")
        for _ in range(2):
            RegistrationFactory(class_offering=offering, status="waitlisted")
        newest = RegistrationFactory(class_offering=offering, status="confirmed")

        emit_instructor_new_registration(newest)
        send_admin_registration_notification(newest)

        (instructor_copy,) = [m.body for m in mail.outbox if m.to == ["teach@example.com"]]
        (admin_copy,) = [m.body for m in _admin_copies("admin@example.com")]
        assert "1/6" in instructor_copy
        assert "5 of 6 left" in admin_copy

    def it_does_not_count_the_waitlist_against_capacity(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        _admin("admin@example.com")
        offering = ClassOfferingFactory(capacity=9, status=ClassOffering.Status.PUBLISHED)
        for _ in range(2):
            RegistrationFactory(class_offering=offering, status="confirmed")
        for _ in range(5):
            RegistrationFactory(class_offering=offering, status="waitlisted")
        newest = RegistrationFactory(class_offering=offering, status="pending")

        send_admin_registration_notification(newest)

        body = "\n".join(m.body for m in mail.outbox)
        assert "6 of 9 left" in body
        assert "1 of 9 left" not in body

    def it_sends_nothing_when_there_is_no_admin(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        registration = RegistrationFactory()

        send_admin_registration_notification(registration)

        assert len(mail.outbox) == 0

    def it_sends_nothing_when_the_setting_is_only_whitespace(db, settings):
        settings.CLASS_ADMIN_NOTIFY_EMAILS = "  ,  , "
        registration = RegistrationFactory()

        send_admin_registration_notification(registration)

        assert len(mail.outbox) == 0
