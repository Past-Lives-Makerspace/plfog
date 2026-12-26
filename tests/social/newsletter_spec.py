"""social.newsletter: the month's class newsletter, built as pictures from its classes, tested, then sent.

Morlock, 2026-12-05: "When someone posts a class, I want it to automatically end up ... ready for the monthly
newsletter." The December send went out as text over a linen picture and Gmail's dark mode made it unreadable,
so it is drawn as pictures, laid out for a phone; and nothing reaches the list until a test of exactly what
would be sent has gone out. Mailchimp is faked: no request leaves these specs.
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from core.integrations import mailchimp
from membership.models import AdminCapability, Member
from membership.services.provisioning import provision_user_for_member
from social import newsletter
from social.models import Newsletter
from social.render import newsletter as render
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in

Cap = AdminCapability.Capability
TZ = timezone.get_current_timezone()


def _at(day: datetime.date, hour: int) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ)


def _month() -> datetime.date:
    return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)


def _publish(day: datetime.date, title: str, **fields: Any) -> ClassOffering:
    offering = ClassOfferingFactory(title=title, price_cents=6000, **fields)
    ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 20))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def _flexible(title: str, **fields: Any) -> ClassOffering:
    """A published schedule-with-the-instructor class: no sessions, only a bookable window."""
    offering = ClassOfferingFactory(
        title=title, price_cents=12000, scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE, **fields
    )
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    offering.class_record.refresh_state()  # the update above skips save, which would have done this
    return offering


def _anytime(title: str, link: str = "https://example.com/any") -> render.AnyTimeClass:
    return render.AnyTimeClass(title=title, who="Kim", price="$120", link=link)


def class_posts_flexible(month: datetime.date) -> tuple[list[Any], list[str]]:
    from social.class_posts import flexible_entries

    return flexible_entries(month.year, month.month)


def _klass(title: str, link: str = "https://example.com/c", photo: bool = True) -> render.NewsletterClass:
    return render.NewsletterClass(
        title=title, guild="Ceramics Guild", first_date="Dec 16",
        photo=Image.new("RGB", (600, 600), (120, 90, 60)) if photo else None,
        when="Wed Dec 16 · 6 to 7:30 PM", who="Anjali", price="$60", about="Hand-build a cup.", link=link,
    )  # fmt: skip


class _Mailchimp:
    """Stands in for the campaign calls; records what was asked. ``answer`` is what a send gets, ``state`` where
    Mailchimp says the campaign stands, and ``after_send`` where it stands once a send was asked for."""

    def __init__(self) -> None:
        self.drafts: list[str] = []
        self.tests: list[list[str]] = []
        self.sent: list[str] = []
        self.ok = True
        self.answer: bool | None = True
        self.state = mailchimp.CampaignState.DRAFT
        self.after_send: mailchimp.CampaignState | None = None

    def install(self, monkeypatch: Any) -> _Mailchimp:
        monkeypatch.setattr(
            mailchimp.MailchimpClient,
            "from_site_config",
            classmethod(lambda cls: cls(mailchimp.MailchimpConfig("key-us17", "list"))),
        )
        monkeypatch.setattr(mailchimp, "save_campaign_draft", self.save)
        monkeypatch.setattr(
            mailchimp, "send_campaign_test", lambda c, cid, emails: self.tests.append(emails) or self.ok
        )
        monkeypatch.setattr(mailchimp, "send_campaign", self.send)
        monkeypatch.setattr(mailchimp, "campaign_state", lambda c, cid: self.state)
        return self

    def send(self, client: Any, campaign_id: str) -> bool | None:
        self.sent.append(campaign_id)
        self.state = self.after_send or self.state
        return self.answer

    def save(self, client: Any, draft: Any, campaign_id: str = "") -> str:
        self.drafts.append(draft.html)
        return campaign_id or "c1"


@pytest.fixture
def chimp(monkeypatch: Any) -> _Mailchimp:
    return _Mailchimp().install(monkeypatch)


@pytest.fixture
def media(settings: Any, tmp_path: Any) -> None:
    settings.STORAGES = {**settings.STORAGES, "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"}}
    settings.MEDIA_ROOT = str(tmp_path)


def _manager() -> Member:
    member: Member = MemberFactory(full_legal_name="Fenwick Sallowmere")
    member.admin_capabilities.create(capability=Cap.SOCIAL_MEDIA_MANAGER)
    provision_user_for_member(member)
    member.refresh_from_db()
    return member


def describe_the_drawing():
    def it_cuts_the_page_into_pictures_where_only_the_buttons_link():
        rows = render.sections(
            "December",
            [("Ceramics Guild", [_klass("Make a Cup!", "https://example.com/cup")])],
            "https://example.com/all",
        )

        pieces = [p for row in rows for p in row]
        assert [p.link for p in pieces if p.link] == ["https://example.com/cup", "https://example.com/all"]
        assert all(p.image.width in (render.PX,) for row in rows if len(row) == 1 for p in row)
        assert all(sum(p.image.width for p in row) == render.PX for row in rows)
        assert any("Make a Cup!" in p.alt and "$60" in p.alt for p in pieces)  # words for readers with images off

    def it_lists_book_any_time_classes_after_the_dated_ones_each_with_its_own_sign_up():
        rows = render.sections(
            "January",
            [("Ceramics Guild", [_klass("Make a Cup!", "https://example.com/cup")])],
            "https://example.com/all",
            any_time=[
                _anytime("Mushroom Magic", "https://example.com/mush"),
                _anytime("Boro Basics", "https://example.com/boro"),
            ],
        )

        pieces = [p for row in rows for p in row]
        assert [p.link for p in pieces if p.link] == [
            "https://example.com/cup", "https://example.com/mush", "https://example.com/boro", "https://example.com/all",
        ]  # fmt: skip
        assert any(p.alt == "Book any time" for p in pieces)
        assert any("Mushroom Magic" in p.alt and "Kim" in p.alt and "$120" in p.alt for p in pieces)
        assert all(sum(p.image.width for p in row) == render.PX for row in rows)

    def it_leaves_the_section_out_when_no_class_is_bookable_any_time():
        rows = render.sections("January", [("Ceramics Guild", [_klass("Cup")])], "x")

        assert not any(p.alt == "Book any time" for row in rows for p in row)

    def it_draws_a_class_without_a_photo_shorter_instead_of_failing():
        with_photo = render.sections("December", [("Ceramics Guild", [_klass("Cup")])], "x")
        without = render.sections("December", [("Ceramics Guild", [_klass("Cup", photo=False)])], "x")

        assert sum(r[0].image.height for r in without) < sum(r[0].image.height for r in with_photo)

    def it_puts_each_guild_on_the_cover_and_falls_back_for_a_full_month():
        cover = render.chapter_cover("December", [("Ceramics Guild", [_klass("Cup")])])
        crowded = render.chapter_cover(
            "December", [(f"Guild {n}", [_klass(f"Class {n}-{m}") for m in range(4)]) for n in range(9)]
        )

        assert cover.size == crowded.size == (render.PX, round(render.H * render.PX / render.W))


@pytest.mark.django_db
def describe_building():
    def it_builds_the_month_from_its_published_classes(media):
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")

        assert newsletter.build(month.year, month.month) == "built"

        letter = Newsletter.objects.get(month=month)
        assert letter.class_count == 1 and "Make a Cup!" in letter.html and "*|UNSUB|*" in letter.html
        assert 'content="light only"' in letter.html  # Apple Mail keeps it as drawn
        assert "utm_source=newsletter" in letter.html

    def it_adds_flexible_classes_bookable_that_month_under_book_any_time(media):
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")
        _flexible("Mushroom Magic")
        _flexible(
            "Boro Basics",
            flexible_starts_on=month - datetime.timedelta(days=40),
            flexible_ends_on=month + datetime.timedelta(days=3),
        )
        _flexible("Ended Intensive", flexible_ends_on=month - datetime.timedelta(days=1))
        _flexible("Not Yet Open", flexible_starts_on=month + datetime.timedelta(days=40))
        _flexible("Private Lesson", is_private=True)

        newsletter.build(month.year, month.month)

        html = Newsletter.objects.get(month=month).html
        assert "Book any time" in html and "Mushroom Magic" in html and "Boro Basics" in html
        assert "Ended Intensive" not in html and "Not Yet Open" not in html and "Private Lesson" not in html
        campaign = f"utm_campaign={month:%b}-catalog".lower()
        mush = ClassOffering.objects.get(title="Mushroom Magic")
        assert f"{mush.public_url}?utm_source=newsletter&amp;utm_medium=email&amp;{campaign}" in html

    def it_leaves_out_a_flexible_class_named_for_a_month_that_has_passed(media):
        month = _month()
        past = (month - datetime.timedelta(days=1)).strftime("%B")
        _publish(month.replace(day=5), "Make a Cup!")
        _flexible(f"Blacksmithing 101 - Pick Your {past} Time")
        _flexible(f"Art Framing 1 on 1 intensive-{past}")
        _flexible(f"Wheel Throwing - {month:%B} Times")

        any_time, skipped = class_posts_flexible(month)

        assert [c.title for c in any_time] == [f"Wheel Throwing - {month:%B} Times"]
        assert sorted(skipped) == sorted(
            [f"Blacksmithing 101 - Pick Your {past} Time", f"Art Framing 1 on 1 intensive-{past}"]
        )

    def it_never_lists_a_seeded_demo_class_under_book_any_time():
        # PastLivesReviewBot on #1612: the query skipped the demo gate (STANDARDS.md, Demo).
        month = _month()
        _flexible("Mushroom Magic")
        _flexible("Demo Forging", slug="demo-forging")

        any_time, _ = class_posts_flexible(month)

        assert [c.title for c in any_time] == ["Mushroom Magic"]

    def it_keeps_a_title_that_uses_may_or_march_as_an_ordinary_word():
        # PastLivesReviewBot nit on #1612: "may" and "march" are words before they are months.
        from social.class_posts import names_past_month

        june = datetime.date(2027, 6, 1)
        assert not names_past_month("Wheel Throwing: you may keep your pot", june)
        assert not names_past_month("Kids Can March to Their Own Drum", june)
        assert names_past_month("Pick Your May Time", june)
        assert names_past_month("Open Studio - May 12", june)
        assert names_past_month("Art Framing intensive-March", june)

    def it_reads_every_book_any_time_class_in_the_same_number_of_queries_however_many_there_are():
        # PastLivesReviewBot on #1612: each class's instructors and page link cost a query apiece.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        month = _month()

        def _read() -> int:
            with CaptureQueriesContext(connection) as seen:
                any_time, _ = class_posts_flexible(month)
                for entry in any_time:
                    _ = entry.offering.public_url
            return len(seen.captured_queries)

        _flexible("Boro Basics")
        one = _read()
        for title in ("Mushroom Magic", "Wheel Throwing", "Picture Framing"):
            _flexible(title)

        assert _read() == one

    def it_saves_each_picture_as_it_is_drawn_rather_than_holding_the_whole_email(media, monkeypatch):
        # The worker (512 MiB) was killed partway through the January 2027 email: every picture of every class
        # stayed in memory until the end (bugs/2026-12-23-newsletter-held-every-picture).
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")
        _publish(month.replace(day=12), "Make a Bowl!")
        events: list[str] = []
        draw, save = render._class, newsletter._save_piece
        monkeypatch.setattr(
            render, "_class", lambda page, item: (events.append(f"draw {item.title}"), draw(page, item))[1]
        )
        monkeypatch.setattr(newsletter, "_save_piece", lambda *a: (events.append("save"), save(*a))[1])

        assert newsletter.build(month.year, month.month) == "built"

        bowl = events.index("draw Make a Bowl!")
        assert "save" in events[:bowl]  # the cover and the cup were saved before the bowl was drawn
        assert Newsletter.objects.get(month=month).class_count == 2

    def it_leaves_a_sent_newsletter_alone_and_empties_a_month_with_no_classes(media):
        month = _month()
        offering = _publish(month.replace(day=5), "Make a Cup!")
        newsletter.build(month.year, month.month)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)

        assert newsletter.build(month.year, month.month) == "emptied"
        assert newsletter.build(month.year, month.month) == "nothing to do"
        Newsletter.objects.filter(month=month).update(status=Newsletter.Status.SENT)
        assert newsletter.build(month.year, month.month) == "sent already"


@pytest.mark.django_db
def describe_testing_then_sending():
    def _built() -> Newsletter:
        return Newsletter.objects.create(month=_month(), html="<html>v1</html>", class_count=1)

    def it_sends_a_test_to_the_person_asking_and_remembers_the_version(chimp):
        letter, member = _built(), _manager()

        newsletter.send_test(letter, member)

        letter.refresh_from_db()
        assert (
            chimp.tests == [[member.user.email]]
            and member.user.email
            and letter.tested_as_built
            and letter.tested_by == member
        )

    def it_refuses_to_send_to_the_list_before_a_test_of_this_exact_version(chimp):
        letter, member = _built(), _manager()

        with pytest.raises(newsletter.NewsletterError):
            newsletter.send(letter, member)
        newsletter.send_test(letter, member)
        Newsletter.objects.update(html="<html>v2: a class changed</html>")
        with pytest.raises(newsletter.NewsletterError):
            newsletter.send(letter, member)
        assert chimp.sent == []

    def it_sends_the_tested_version_once(chimp):
        letter, member = _built(), _manager()
        newsletter.send_test(letter, member)

        newsletter.send(letter, member)

        letter.refresh_from_db()
        assert chimp.sent == ["c1"] and chimp.drafts[-1] == "<html>v1</html>"
        assert letter.status == Newsletter.Status.SENT and letter.sent_by == member
        with pytest.raises(newsletter.NewsletterError):
            newsletter.send(letter, member)

    def it_says_so_when_mailchimp_refuses_and_marks_nothing_sent(chimp):
        letter, member = _built(), _manager()
        newsletter.send_test(letter, member)
        chimp.answer = False

        with pytest.raises(newsletter.NewsletterError, match="Nothing went out"):
            newsletter.send(letter, member)
        letter.refresh_from_db()
        assert (letter.status, letter.sent_at, letter.sent_by) == (Newsletter.Status.DRAFT, None, None)


@pytest.mark.django_db
def describe_the_tab():
    def it_is_the_managers_alone(client):
        assert signed_in(MemberFactory()).get(reverse("social:newsletter")).status_code in (302, 403, 404)
        page = signed_in(_manager()).get(reverse("social:newsletter"))
        assert page.status_code == 200 and b'data-social-tab="newsletter"' in page.content

    def it_keeps_send_to_the_list_off_until_a_test_and_sends_through_the_buttons(chimp):
        manager = _manager()
        letter = Newsletter.objects.create(month=_month(), html="<html>v1</html>", class_count=1)
        client = signed_in(manager)
        url = f"{reverse('social:newsletter')}?month={letter.month:%Y-%m}"

        assert (
            b'data-social-newsletter-send data-guidance-target="social.newsletter-send" disabled'
            in client.get(url).content
        )
        client.post(reverse("social:newsletter_test", args=[letter.pk]))
        assert (
            b'data-social-newsletter-send data-guidance-target="social.newsletter-send" disabled'
            not in client.get(url).content
        )
        response = client.post(reverse("social:newsletter_send", args=[letter.pk]))

        assert chimp.sent == ["c1"]
        assert any("on its way" in str(m) for m in get_messages(response.wsgi_request))


class _Response:
    def __init__(self, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.status_code, self.ok = status, 200 <= status < 300
        self._body = body
        self.content = b"x" if body is not None else b""
        self.text = str(body)

    def json(self) -> dict[str, Any]:
        return self._body or {}


def describe_mailchimp_campaigns():
    def _client() -> mailchimp.MailchimpClient:
        return mailchimp.MailchimpClient(mailchimp.MailchimpConfig("key-us17", "list-1"))

    def _draft() -> mailchimp.CampaignDraft:
        return mailchimp.CampaignDraft(
            subject="S", preview_text="P", title="T", from_name="F", reply_to="r@x", html="<h>"
        )

    def _wire(monkeypatch: Any, replies: dict[tuple[str, str], _Response]) -> list[tuple[str, str]]:
        calls: list[tuple[str, str]] = []

        def request(method: str, url: str, **kwargs: Any) -> _Response:
            path = url.split("/3.0", 1)[1].split("?", 1)[0]
            calls.append((method, path))
            return replies.get((method, path), _Response(200, {}))

        monkeypatch.setattr(mailchimp.requests, "request", request)
        return calls

    def it_makes_a_new_draft_to_the_list_and_sets_its_html(monkeypatch):
        calls = _wire(monkeypatch, {("POST", "/campaigns"): _Response(200, {"id": "new1"})})

        assert mailchimp.save_campaign_draft(_client(), _draft()) == "new1"
        assert calls == [("POST", "/campaigns"), ("PUT", "/campaigns/new1/content")]

    def it_only_ever_updates_the_campaign_it_is_given(monkeypatch):
        calls = _wire(monkeypatch, {})
        assert mailchimp.save_campaign_draft(_client(), _draft(), "c1") == "c1"
        assert calls == [("PATCH", "/campaigns/c1"), ("PUT", "/campaigns/c1/content")]

    @pytest.mark.parametrize(
        ("reply", "state"),
        [
            (_Response(200, {"status": "save"}), "draft"),
            (_Response(200, {"status": "sending"}), "out"),
            (_Response(200, {"status": "schedule"}), "out"),
            (_Response(200, {"status": "sent"}), "out"),
            (_Response(200, {"status": "canceled"}), "unknown"),
            (_Response(404, {"detail": "gone"}), "gone"),
            (_Response(503, {"detail": "down"}), "unknown"),
        ],
    )
    def it_reads_where_a_campaign_stands(monkeypatch, reply, state):
        _wire(monkeypatch, {("GET", "/campaigns/c1"): reply})
        assert mailchimp.campaign_state(_client(), "c1") == state

    def it_reads_no_answer_and_a_page_that_is_not_json_as_unknown(monkeypatch):
        class Page(_Response):
            def json(self) -> dict[str, Any]:
                raise ValueError("not JSON")

        _wire(monkeypatch, {("GET", "/campaigns/c1"): Page(200, {})})
        assert mailchimp.campaign_state(_client(), "c1") == "unknown"
        assert mailchimp.campaign_state(mailchimp.MailchimpClient(None), "c1") == "unknown"

    def it_answers_blank_or_false_when_mailchimp_refuses_or_is_not_set_up(monkeypatch):
        _wire(monkeypatch, {("POST", "/campaigns"): _Response(400, {"detail": "no"})})
        assert mailchimp.save_campaign_draft(_client(), _draft()) == ""
        assert mailchimp.save_campaign_draft(mailchimp.MailchimpClient(None), _draft()) == ""
        _wire(monkeypatch, {("POST", "/campaigns/c1/actions/send"): _Response(400, {"detail": "no"})})
        assert mailchimp.send_campaign(_client(), "c1") is False
        assert mailchimp.send_campaign_test(_client(), "c1", ["a@x"]) is True

    def it_answers_blank_when_the_update_or_the_html_is_refused(monkeypatch):
        _wire(
            monkeypatch,
            {("PATCH", "/campaigns/c1"): _Response(400, {})},
        )
        assert mailchimp.save_campaign_draft(_client(), _draft(), "c1") == ""
        _wire(
            monkeypatch,
            {("POST", "/campaigns"): _Response(200, {"id": "n"}), ("PUT", "/campaigns/n/content"): _Response(400, {})},
        )
        assert mailchimp.save_campaign_draft(_client(), _draft()) == ""

    def it_never_reports_a_send_with_no_clear_answer_as_a_refusal(monkeypatch):
        def silent(*args: Any, **kwargs: Any) -> _Response:
            raise mailchimp.requests.Timeout("no answer")

        _wire(monkeypatch, {("POST", "/campaigns/c1/actions/send"): _Response(504, {"detail": "gateway"})})
        assert mailchimp.send_campaign(_client(), "c1") is None
        monkeypatch.setattr(mailchimp.requests, "request", silent)
        assert mailchimp.send_campaign(_client(), "c1") is None
        assert mailchimp.campaign_state(_client(), "c1") == "unknown"


def describe_the_details():
    def it_shows_a_scarce_seat_count_and_a_class_with_no_words():
        item = render.NewsletterClass(
            title="Sushi", guild="Ceramics Guild", first_date="Dec 30", photo=None, when="Wed Dec 30",
            who="Anjali", price="$65", about="", link="https://example.com/s", seats_note="Only 1 seat left",
        )  # fmt: skip
        rows = render.sections("December", [("Ceramics Guild", [item])], "x")

        assert any("Only 1 seat left" in p.alt for row in rows for p in row)

    def it_gives_a_class_saved_without_a_photo_none():
        class Broken:
            def slides(self) -> Any:
                raise ValueError("The 'image' attribute has no file associated with it.")

        assert newsletter._photo(Broken()) is None

    @pytest.mark.django_db
    def it_reuses_a_saved_picture_and_the_saved_paisley(media):
        piece = render.Piece(Image.new("RGB", (10, 10)))
        month = _month()

        assert newsletter._save_piece(piece, month, 1) == newsletter._save_piece(piece, month, 1)
        assert newsletter._backdrop_url() == newsletter._backdrop_url()


@pytest.mark.django_db
def describe_refusals():
    def _letter(**fields: Any) -> Newsletter:
        return Newsletter.objects.create(month=_month(), **{"html": "<html>v1</html>", **fields})

    def it_refuses_a_test_of_a_sent_or_empty_newsletter_or_for_someone_with_no_email(chimp):
        member = _manager()
        with pytest.raises(newsletter.NewsletterError, match="already gone out"):
            newsletter.send_test(_letter(status=Newsletter.Status.SENT), member)
        Newsletter.objects.all().delete()
        with pytest.raises(newsletter.NewsletterError, match="no classes"):
            newsletter.send_test(_letter(html=""), member)
        Newsletter.objects.all().delete()
        with pytest.raises(newsletter.NewsletterError, match="no email"):
            newsletter.send_test(_letter(), MemberFactory())
        assert chimp.tests == []

    def it_says_so_when_the_test_does_not_send(chimp):
        chimp.ok = False
        with pytest.raises(newsletter.NewsletterError, match="didn't send the test"):
            newsletter.send_test(_letter(), _manager())

    def it_says_so_when_mailchimp_is_not_set_up_or_refuses_the_draft(monkeypatch):
        monkeypatch.setattr(mailchimp.MailchimpClient, "from_site_config", classmethod(lambda cls: cls(None)))
        with pytest.raises(newsletter.NewsletterError, match="isn't set up"):
            newsletter.send_test(_letter(), _manager())
        monkeypatch.setattr(
            mailchimp.MailchimpClient,
            "from_site_config",
            classmethod(lambda cls: cls(mailchimp.MailchimpConfig("k-us1", "l"))),
        )
        monkeypatch.setattr(mailchimp, "save_campaign_draft", lambda *a, **k: "")
        with pytest.raises(newsletter.NewsletterError, match="didn't take the draft"):
            newsletter.send_test(Newsletter.objects.get(), _manager())

    def it_shows_why_on_the_tab_when_a_button_is_refused(chimp):
        manager = _manager()
        letter = _letter()
        response = signed_in(manager).post(reverse("social:newsletter_send", args=[letter.pk]))

        assert any("test of this version first" in str(m) for m in get_messages(response.wsgi_request))
        assert chimp.sent == []

    def it_builds_from_the_tab(media):
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")

        signed_in(_manager()).post(reverse("social:build_month", args=["newsletter", month.year, month.month]))

        assert Newsletter.objects.get(month=month).class_count == 1
