"""Facility tour work on the durable task queue (:mod:`core.tasks`)."""

from __future__ import annotations

from django.tasks import task


@task
def lapse_tour_request(booking_id: int) -> None:
    """Hand the request to another free guide, or cancel it, if its guide has not answered by its confirm by time (#1409).

    Queued for that moment (``run_after``) when the request is made, never polled
    (:func:`tours.booking.lapse_request`). Safe to run twice: a request already answered,
    cancelled, handed off or not yet due is left alone.
    """
    from tours.booking import lapse_request

    lapse_request(booking_id)


@task
def send_missed_you_email(booking_id: int) -> None:
    """Email Sorry we missed you! to a visitor marked No show (#1596).

    Queued for the tour's end plus 24 hours (``run_after``) when it is marked No show, or at once when
    marked later than that (:func:`tours.booking.mark_tour_outcome`), never polled. Safe to run twice:
    :func:`tours.notify.send_missed_you` claims the booking first and re-checks it is still No show.
    """
    from tours.notify import send_missed_you

    send_missed_you(booking_id)


#: The Mailchimp tags a tour visitor's opt-in carries (feedback request #35).
NEWSLETTER_TAG = "tour-visitor"
STUDIO_TAG = "tour-studio-interest"


@task
def subscribe_tour_visitor(booking_id: int) -> None:
    """Subscribe a tour visitor who ticked the newsletter box to the Mailchimp list (#35).

    The class registration form's list (``MailchimpClient``), tagged ``tour-visitor``, plus
    ``tour-studio-interest`` when they ticked the studio box. Mailchimp's upsert makes a second
    run harmless; nothing happens while Mailchimp is not set up or the booking is gone. Once the
    visitor is on the list, their Mailchimp series tags are synced (#1396): the sync the booking's
    save queued may have run before the contact existed, and found nobody to tag.
    """
    from core.integrations.mailchimp import MailchimpClient
    from tours.models import TourBooking

    booking = TourBooking.objects.filter(pk=booking_id, wants_newsletter=True).first()
    if booking is None:
        return
    client = MailchimpClient.from_site_config()
    if not client.enabled:
        return
    first, _, last = booking.visitor_name.strip().partition(" ")
    tags = [NEWSLETTER_TAG, *([STUDIO_TAG] if booking.wants_studio else [])]
    if client.subscribe(email=booking.visitor_email, first_name=first, last_name=last.strip(), tags=tags):
        from core.mailchimp_tags import queue_tag_sync

        queue_tag_sync(booking.visitor_email)
