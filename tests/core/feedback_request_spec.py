"""BDD specs for FeedbackRequest: saving a Feedback page send and telling the sender (#693)."""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image

from django.contrib.auth.models import User

from core.events.registry import (
    FEEDBACK_COMMENT_ADDED,
    FEEDBACK_MEMBER_REPLIED,
    FEEDBACK_REQUEST_ASSIGNED,
    FEEDBACK_REQUEST_UPDATED,
    Channel,
)
from core.models import (
    EventDelivery,
    FeedbackComment,
    FeedbackCommentPhoto,
    FeedbackRequest,
    FeedbackRequestError,
    FeedbackRequestPhoto,
    Notification,
    NotificationPreference,
    PushSubscription,
)
from tests.core.factories import FeedbackRequestFactory
from tests.membership.factories import UserFactory

pytestmark = pytest.mark.django_db

Status = FeedbackRequest.Status
Category = FeedbackRequest.Category


def _photo(name: str = "shot.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (1, 1)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@pytest.fixture
def admin() -> User:
    return User.objects.create_superuser(username="inboxadmin", password="pass", email="inboxadmin@example.com")


@pytest.fixture
def pushed() -> Iterator[MagicMock]:
    with patch("core.events.channels.send_web_push") as send_web_push:
        yield send_web_push


def _update(request: FeedbackRequest, admin: User, *, status: str, note: str = "", github: str = "") -> bool:
    return request.apply_admin_update(status=status, comment=note, github_issue_url=github, actor=admin)


def _staff_comments(request: FeedbackRequest) -> list[str]:
    return [comment.body for comment in request.comments.all() if comment.is_from_staff]


def _bells(request: FeedbackRequest) -> list[Notification]:
    return list(Notification.objects.filter(user=request.user, trigger=FEEDBACK_REQUEST_UPDATED))


def describe_submit():
    def it_saves_the_request_as_received_with_its_photos():
        user = UserFactory()
        first, second = _photo("first.png"), _photo("second.png")

        request = FeedbackRequest.submit(
            user=user, category=Category.BUG, subject="Broken", message="It broke", photos=[first, second]
        )

        request.refresh_from_db()
        assert (request.user, request.category, request.subject, request.message) == (
            user,
            Category.BUG,
            "Broken",
            "It broke",
        )
        assert request.status == Status.RECEIVED
        assert request.live_notified_at is None
        assert request.photos.count() == 2

    def it_leaves_each_upload_rewound_for_the_email_that_attaches_it():
        photo = _photo()

        FeedbackRequest.submit(user=UserFactory(), category=Category.BUG, subject="s", message="m", photos=[photo])

        assert photo.tell() == 0
        assert photo.read()

    def it_saves_a_request_with_no_photos():
        request = FeedbackRequest.submit(
            user=UserFactory(), category=Category.FEEDBACK, subject="s", message="m", photos=[]
        )

        assert request.photos.count() == 0


def describe_querysets():
    def it_lists_only_the_senders_requests_newest_first():
        user = UserFactory()
        older = FeedbackRequestFactory(user=user)
        newer = FeedbackRequestFactory(user=user)
        FeedbackRequestFactory()
        FeedbackRequest.objects.filter(pk=older.pk).update(created_at=timezone.now() - timezone.timedelta(days=2))

        assert list(FeedbackRequest.objects.sent_by(user)) == [newer, older]

    def it_counts_only_received_requests_as_new():
        received = FeedbackRequestFactory()
        FeedbackRequestFactory(status=Status.PLANNED)

        assert list(FeedbackRequest.objects.received()) == [received]


def describe_labels():
    @pytest.mark.parametrize(
        ("category", "status", "label", "phrase", "tone"),
        [
            (Category.FEATURE, Status.RECEIVED, "Received", "received", "neutral"),
            (Category.BUG, Status.BACKLOG, "Backlog", "in the backlog", "info"),
            (Category.FEATURE, Status.PLANNED, "Planned", "planned", "primary"),
            (Category.FEATURE, Status.BUILDING, "Building", "being built", "primary"),
            (Category.FEATURE, Status.LIVE, "Live", "live", "ok"),
            (Category.BUG, Status.LIVE, "Fixed", "fixed", "ok"),
            (Category.FEEDBACK, Status.LIVE, "Live", "live", "ok"),
            (Category.BUG, Status.NOT_PLANNED, "Not planned", "not planned", "neutral"),
            (Category.BUG, Status.NOT_A_BUG, "Not a bug", "closed as not a bug", "neutral"),
            (Category.FEEDBACK, Status.CLOSED, "Closed", "closed", "neutral"),
        ],
    )
    def it_words_each_status_for_the_member(category: str, status: str, label: str, phrase: str, tone: str):
        request = FeedbackRequestFactory.build(category=category, status=status)

        assert (request.status_label, request.status_phrase, request.status_tone) == (label, phrase, tone)

    def it_names_itself_by_number_subject_and_status():
        request = FeedbackRequestFactory(subject="Dark mode", status=Status.PLANNED)

        assert str(request) == f"#{request.pk} Dark mode (Planned)"

    def it_names_a_photo_by_its_request():
        request = FeedbackRequest.submit(
            user=UserFactory(), category=Category.BUG, subject="s", message="m", photos=[_photo()]
        )
        photo = FeedbackRequestPhoto.objects.get()

        assert str(photo) == f"Photo {photo.pk} on request #{request.pk}"

    def it_calls_the_sender_by_name_else_email():
        named = FeedbackRequestFactory(user=UserFactory(first_name="Robin", last_name="Vale"))
        unnamed = FeedbackRequestFactory(user=UserFactory(email="quiet@example.com"))

        assert named.sender_label == "Robin Vale"
        assert unnamed.sender_label == "quiet@example.com"

    def it_links_the_sender_to_the_open_row_and_the_admin_to_the_inbox(settings):
        settings.MEMBER_BASE_URL = "https://members.example"
        request = FeedbackRequestFactory()

        assert request.anchor == f"request-{request.pk}"
        assert request.member_url == f"https://members.example/feedback/#request-{request.pk}"
        assert request.inbox_url == f"https://members.example/manage/feedback/{request.pk}/"


def describe_apply_admin_update():
    @pytest.mark.parametrize("status", [Status.BACKLOG, Status.PLANNED, Status.BUILDING, Status.LIVE])
    def it_tells_the_sender_once_on_each_move_forward(admin: User, status: str):
        request = FeedbackRequestFactory()

        assert _update(request, admin, status=status) is True

        [bell] = _bells(request)
        assert bell.title == f"Your request is {request.status_phrase}"
        assert bell.body == request.subject
        [message] = mail.outbox
        assert message.to == [request.user.email]
        assert message.subject == f"Your request: {request.subject} is {request.status_phrase}"

    def it_moves_to_backlog_with_no_comment_or_issue_link_and_keeps_it_open(admin: User):
        request = FeedbackRequestFactory(category=Category.FEATURE)

        assert _update(request, admin, status=Status.BACKLOG) is True

        request.refresh_from_db()
        assert (request.status, request.github_issue_url, request.comments.count()) == (Status.BACKLOG, "", 0)
        assert list(FeedbackRequest.objects.open()) == [request]
        assert list(FeedbackRequest.objects.received()) == []
        [message] = mail.outbox
        assert message.subject == f"Your request: {request.subject} is in the backlog"

    def it_tells_the_sender_not_planned_with_the_reason(admin: User):
        request = FeedbackRequestFactory()

        assert _update(request, admin, status=Status.NOT_PLANNED, note="Out of scope for this year.") is True

        [message] = mail.outbox
        assert "is not planned" in message.subject
        assert "Out of scope for this year." in message.body
        html = message.alternatives[0][0]
        assert "Out of scope for this year." in html
        assert request.member_url in html

    def it_refuses_not_planned_without_a_reason(admin: User):
        request = FeedbackRequestFactory()

        with pytest.raises(FeedbackRequestError, match="why"):
            _update(request, admin, status=Status.NOT_PLANNED, note="   ")

        request.refresh_from_db()
        assert request.status == Status.RECEIVED
        assert _bells(request) == []

    def it_does_not_notify_twice_for_the_same_status(admin: User):
        request = FeedbackRequestFactory()
        _update(request, admin, status=Status.PLANNED)

        assert _update(request, admin, status=Status.PLANNED) is False

        assert len(_bells(request)) == 1
        assert len(mail.outbox) == 1

    def it_notifies_again_on_a_later_return_to_a_status(admin: User):
        request = FeedbackRequestFactory()
        _update(request, admin, status=Status.PLANNED)
        _update(request, admin, status=Status.BUILDING)

        _update(request, admin, status=Status.PLANNED)

        assert len(_bells(request)) == 3
        assert EventDelivery.objects.filter(event_key=FEEDBACK_REQUEST_UPDATED, channel=Channel.EMAIL).count() == 3

    def it_stays_quiet_on_a_move_back_to_received(admin: User):
        request = FeedbackRequestFactory(status=Status.PLANNED)

        assert _update(request, admin, status=Status.RECEIVED) is False

        assert _bells(request) == []
        request.refresh_from_db()
        assert request.status == Status.RECEIVED

    def it_posts_a_comment_with_no_status_move_and_tells_the_sender_about_it(admin: User):
        request = FeedbackRequestFactory(category=Category.FEEDBACK)

        assert _update(request, admin, status=Status.RECEIVED, note="Thanks, passed it on.") is True

        [message] = mail.outbox
        assert message.subject == f"Past Lives wrote on your request: {request.subject}"
        assert "Thanks, passed it on." in message.body
        assert _staff_comments(request) == ["Thanks, passed it on."]
        assert _bells(request) == []

    def it_sends_one_notice_carrying_the_comment_when_the_status_moves_with_one(admin: User):
        request = FeedbackRequestFactory()

        _update(request, admin, status=Status.BUILDING, note="Started this week.")

        assert len(_bells(request)) == 1
        [message] = mail.outbox
        assert "is being built" in message.subject
        assert "Started this week." in message.body
        assert _staff_comments(request) == ["Started this week."]
        assert not Notification.objects.filter(trigger=FEEDBACK_COMMENT_ADDED).exists()

    def it_posts_a_comment_every_time_one_is_written(admin: User):
        request = FeedbackRequestFactory(status=Status.PLANNED)

        assert _update(request, admin, status=Status.PLANNED, note="Soon.") is True
        assert _update(request, admin, status=Status.PLANNED, note="Soon.") is True

        assert _staff_comments(request) == ["Soon.", "Soon."]
        assert len(mail.outbox) == 2

    def it_stays_quiet_with_no_move_and_no_comment(admin: User):
        request = FeedbackRequestFactory(status=Status.PLANNED)

        assert _update(request, admin, status=Status.PLANNED, note="   ") is False

        assert _bells(request) == []
        assert request.comments.count() == 0

    def it_leaves_no_missing_marker_when_there_is_no_note(admin: User):
        request = FeedbackRequestFactory()

        _update(request, admin, status=Status.PLANNED)

        [message] = mail.outbox
        assert "missing" not in message.body
        assert "A note from Past Lives" not in message.body

    def it_escapes_the_note_in_the_html_email(admin: User):
        request = FeedbackRequestFactory()

        _update(request, admin, status=Status.PLANNED, note="<script>x</script>")

        html = mail.outbox[0].alternatives[0][0]
        assert "<script>x</script>" not in html
        assert "&lt;script&gt;x&lt;/script&gt;" in html

    def it_saves_the_github_link_without_telling_the_sender(admin: User):
        request = FeedbackRequestFactory()

        assert _update(request, admin, status=Status.RECEIVED, github="https://github.com/o/r/issues/1") is False

        request.refresh_from_db()
        assert request.github_issue_url == "https://github.com/o/r/issues/1"
        assert _bells(request) == []

    def it_stamps_the_status_date_only_when_the_status_changes(admin: User):
        request = FeedbackRequestFactory()
        first = request.status_changed_at
        _update(request, admin, status=Status.PLANNED)
        moved = request.status_changed_at

        _update(request, admin, status=Status.PLANNED, note="A comment.")

        assert moved > first
        assert request.status_changed_at == moved

    def it_stamps_live_notified_when_the_sender_hears_it_is_live(admin: User):
        request = FeedbackRequestFactory()

        _update(request, admin, status=Status.LIVE)

        request.refresh_from_db()
        assert request.live_notified_at is not None

    def it_leaves_live_notified_unset_for_other_moves(admin: User):
        request = FeedbackRequestFactory()

        _update(request, admin, status=Status.BUILDING)

        assert request.live_notified_at is None

    def it_respects_the_senders_email_choice_and_still_rings_the_bell(admin: User):
        request = FeedbackRequestFactory()
        NotificationPreference.objects.create(
            user=request.user, event_key=FEEDBACK_REQUEST_UPDATED, channel=Channel.EMAIL.value, enabled=False
        )

        _update(request, admin, status=Status.PLANNED)

        assert len(_bells(request)) == 1
        assert mail.outbox == []

    def it_pushes_only_when_the_sender_turned_push_on(admin: User, pushed: MagicMock):
        quiet = FeedbackRequestFactory()
        PushSubscription.objects.create(user=quiet.user, endpoint="https://push/quiet", p256dh="k", auth="a")
        loud = FeedbackRequestFactory()
        PushSubscription.objects.create(user=loud.user, endpoint="https://push/loud", p256dh="k", auth="a")
        NotificationPreference.objects.create(
            user=loud.user, event_key=FEEDBACK_REQUEST_UPDATED, channel=Channel.PUSH.value, enabled=True
        )

        _update(quiet, admin, status=Status.PLANNED)
        assert not pushed.called
        _update(loud, admin, status=Status.PLANNED)

        pushed.assert_called_once()
        assert pushed.call_args.kwargs["body"] == loud.subject


def describe_mark_live():
    def it_moves_the_request_live_keeping_its_link_and_posting_no_comment(admin: User):
        request = FeedbackRequestFactory(status=Status.BUILDING, github_issue_url="https://github.com/o/r/issues/2")

        assert request.mark_live(actor=admin) is True

        request.refresh_from_db()
        assert request.status == Status.LIVE
        assert request.github_issue_url == "https://github.com/o/r/issues/2"
        assert request.comments.count() == 0
        assert "is live" in mail.outbox[0].subject

    def it_says_fixed_for_a_bug_report(admin: User):
        request = FeedbackRequestFactory(category=Category.BUG)

        request.mark_live(actor=admin)

        assert mail.outbox[0].subject == f"Your request: {request.subject} is fixed"

    def it_does_nothing_for_a_request_already_live(admin: User):
        request = FeedbackRequestFactory()
        request.mark_live(actor=admin)

        assert request.mark_live(actor=admin) is False

        assert len(_bells(request)) == 1


def describe_two_saves_at_once():
    def it_notifies_only_the_first_of_two_identical_saves_from_stale_copies(admin: User):
        request = FeedbackRequestFactory()
        first = FeedbackRequest.objects.get(pk=request.pk)
        second = FeedbackRequest.objects.get(pk=request.pk)  # loaded before the first save, like a double click

        assert _update(first, admin, status=Status.PLANNED) is True
        assert _update(second, admin, status=Status.PLANNED) is False

        assert len(_bells(request)) == 1
        assert len(mail.outbox) == 1
        assert second.status == Status.PLANNED

    def it_notifies_only_the_first_of_two_mark_live_clicks(admin: User):
        request = FeedbackRequestFactory(status=Status.BUILDING)
        first = FeedbackRequest.objects.get(pk=request.pk)
        second = FeedbackRequest.objects.get(pk=request.pk)

        assert first.mark_live(actor=admin) is True
        assert second.mark_live(actor=admin) is False

        assert len(_bells(request)) == 1

    def it_compares_against_the_row_locked_for_update(admin: User, monkeypatch: pytest.MonkeyPatch):
        from core.models import FeedbackRequestQuerySet

        locked: list[bool] = []
        original = FeedbackRequestQuerySet.select_for_update

        def spy(queryset: FeedbackRequestQuerySet, *args: object, **kwargs: object) -> FeedbackRequestQuerySet:
            locked.append(True)
            return original(queryset, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(FeedbackRequestQuerySet, "select_for_update", spy)
        request = FeedbackRequestFactory()

        _update(request, admin, status=Status.PLANNED)
        request.mark_live(actor=admin)

        assert locked == [True, True]


def describe_the_comment_in_a_notice():
    def it_leaves_out_comments_from_earlier_saves(admin: User):
        request = FeedbackRequestFactory()
        _update(request, admin, status=Status.PLANNED, note="Zzplanned comment")
        mail.outbox.clear()

        _update(request, admin, status=Status.BUILDING)
        request.mark_live(actor=admin)

        assert len(mail.outbox) == 2
        for message in mail.outbox:
            assert "Zzplanned comment" not in message.body
            assert "Zzplanned comment" not in message.alternatives[0][0]
        assert _staff_comments(request) == ["Zzplanned comment"]

    def it_keeps_the_not_planned_reason_in_the_thread_when_the_request_goes_live(admin: User):
        request = FeedbackRequestFactory()
        _update(request, admin, status=Status.NOT_PLANNED, note="Zzno room this year")
        mail.outbox.clear()

        request.mark_live(actor=admin)

        assert request.status == Status.LIVE
        assert "Zzno room this year" not in mail.outbox[0].body
        assert _staff_comments(request) == ["Zzno room this year"]

    def it_saves_again_on_not_planned_without_a_new_comment(admin: User):
        request = FeedbackRequestFactory()
        _update(request, admin, status=Status.NOT_PLANNED, note="Zzreason")

        assert _update(request, admin, status=Status.NOT_PLANNED, github="https://github.com/o/r/issues/3") is False

        assert request.github_issue_url == "https://github.com/o/r/issues/3"


def describe_general_feedback():
    @pytest.mark.parametrize(
        "status", [Status.BACKLOG, Status.PLANNED, Status.BUILDING, Status.LIVE, Status.NOT_PLANNED]
    )
    def it_refuses_any_status_but_received(admin: User, status: str):
        request = FeedbackRequestFactory(category=Category.FEEDBACK)

        with pytest.raises(FeedbackRequestError, match="Received or Closed"):
            _update(request, admin, status=status, note="A reason.")

        request.refresh_from_db()
        assert request.status == Status.RECEIVED
        assert _bells(request) == []

    def it_refuses_mark_live(admin: User):
        request = FeedbackRequestFactory(category=Category.FEEDBACK)

        with pytest.raises(FeedbackRequestError):
            request.mark_live(actor=admin)

        assert mail.outbox == []

    def it_still_notifies_a_comment_only_reply(admin: User):
        request = FeedbackRequestFactory(category=Category.FEEDBACK)

        assert _update(request, admin, status=Status.RECEIVED, note="Thank you!") is True

        assert "Thank you!" in mail.outbox[0].body

    def it_stays_received_only_for_general_feedback():
        assert FeedbackRequestFactory.build(category=Category.FEEDBACK).stays_received is True
        assert FeedbackRequestFactory.build(category=Category.BUG).stays_received is False


def _webmaster(username: str) -> User:
    from membership.models import AdminCapability

    user = UserFactory(username=username, email=f"{username}@example.com")
    user.member.admin_capabilities.create(capability=AdminCapability.Capability.WEBMASTER)  # type: ignore[attr-defined]
    return user


def describe_add_comment():
    def describe_from_past_lives():
        def it_saves_the_comment_with_its_photos_and_tells_the_sender(admin: User):
            request = FeedbackRequestFactory()

            comment = request.add_comment(author=admin, body="  Which phone?  ", photos=[_photo(), _photo("b.png")])

            assert (comment.body, comment.author, comment.is_from_staff) == ("Which phone?", admin, True)
            assert comment.photos.count() == 2
            [bell] = Notification.objects.filter(user=request.user, trigger=FEEDBACK_COMMENT_ADDED)
            assert (bell.title, bell.body) == ("Past Lives wrote on your request", "Which phone?")
            [message] = mail.outbox
            assert message.to == [request.user.email]
            assert message.subject == f"Past Lives wrote on your request: {request.subject}"
            assert request.member_url in message.body

        def it_tells_the_sender_every_time(admin: User):
            request = FeedbackRequestFactory()

            request.add_comment(author=admin, body="One", photos=[])
            request.add_comment(author=admin, body="One", photos=[])

            assert Notification.objects.filter(trigger=FEEDBACK_COMMENT_ADDED).count() == 2

        def it_escapes_the_comment_in_the_html_email(admin: User):
            request = FeedbackRequestFactory()

            request.add_comment(author=admin, body="<b>hi</b>", photos=[])

            html = mail.outbox[0].alternatives[0][0]
            assert "<b>hi</b>" not in html
            assert "&lt;b&gt;hi&lt;/b&gt;" in html

        def it_marks_the_request_seen_by_staff(admin: User):
            request = FeedbackRequestFactory()

            comment = request.add_comment(author=admin, body="Hi", photos=[])

            request.refresh_from_db()
            assert request.staff_seen_at == comment.created_at

    def describe_from_the_sender():
        def it_tells_the_webmasters_but_not_a_plain_admin(admin: User, django_capture_on_commit_callbacks):
            webmaster = _webmaster("webby")
            request = FeedbackRequestFactory()

            with django_capture_on_commit_callbacks(execute=True):
                comment = request.add_comment(author=request.user, body="It is a Pixel 8.", photos=[_photo()])

            assert comment.is_from_staff is False
            [bell] = Notification.objects.filter(trigger=FEEDBACK_MEMBER_REPLIED)
            assert bell.user == webmaster
            assert bell.title == f"{request.sender_label} wrote back on a request"
            assert bell.body == "It is a Pixel 8."
            [message] = mail.outbox
            assert message.to == [webmaster.email]
            assert request.inbox_url in message.body
            assert not Notification.objects.filter(user=request.user).exists()

        def it_never_tells_a_webmaster_about_their_own_comment(django_capture_on_commit_callbacks):
            sender = _webmaster("selfsender")
            other = _webmaster("otherweb")
            request = FeedbackRequestFactory(user=sender)

            with django_capture_on_commit_callbacks(execute=True):
                request.add_comment(author=sender, body="Me again", photos=[])

            assert list(Notification.objects.values_list("user", flat=True)) == [other.pk]

        def it_tells_nobody_when_no_one_holds_webmaster(django_capture_on_commit_callbacks):
            request = FeedbackRequestFactory()

            with django_capture_on_commit_callbacks(execute=True):
                request.add_comment(author=request.user, body="Hello?", photos=[])

            assert not Notification.objects.exists()
            assert mail.outbox == []
            assert request.comments.count() == 1

        def it_puts_the_request_under_member_replied(django_capture_on_commit_callbacks):
            request = FeedbackRequestFactory()

            with django_capture_on_commit_callbacks(execute=True):
                comment = request.add_comment(author=request.user, body="More", photos=[])

            request.refresh_from_db()
            assert request.member_replied_at is not None and request.member_replied_at >= comment.created_at
            assert request.has_member_reply is True
            assert list(FeedbackRequest.objects.member_replied()) == [request]


def describe_member_replied():
    def it_is_off_with_no_reply():
        request = FeedbackRequestFactory()

        assert request.has_member_reply is False
        assert list(FeedbackRequest.objects.member_replied()) == []

    def it_clears_once_an_admin_opens_the_request(django_capture_on_commit_callbacks):
        request = FeedbackRequestFactory()
        with django_capture_on_commit_callbacks(execute=True):
            request.add_comment(author=request.user, body="More", photos=[])

        request.mark_seen_by_staff()

        request.refresh_from_db()
        assert request.has_member_reply is False
        assert list(FeedbackRequest.objects.member_replied()) == []

    def it_comes_back_when_the_sender_writes_after_that(django_capture_on_commit_callbacks):
        request = FeedbackRequestFactory()
        request.mark_seen_by_staff()

        with django_capture_on_commit_callbacks(execute=True):
            request.add_comment(author=request.user, body="Still broken", photos=[])

        request.refresh_from_db()
        assert request.has_member_reply is True
        assert list(FeedbackRequest.objects.member_replied()) == [request]


def describe_comments():
    def it_names_itself_and_its_photos(admin: User):
        request = FeedbackRequestFactory()
        comment = request.add_comment(author=admin, body="Hi", photos=[_photo()])
        photo = FeedbackCommentPhoto.objects.get()

        assert str(comment) == f"Comment {comment.pk} on request #{request.pk}"
        assert str(photo) == f"Photo {photo.pk} on comment {comment.pk}"

    def it_signs_as_the_sender_an_admin_by_name_or_past_lives():
        request = FeedbackRequestFactory(user=UserFactory(first_name="Robin", last_name="Vale"))
        named = UserFactory(first_name="Dana", last_name="Reyes")
        nameless = UserFactory(first_name="", last_name="")
        from membership.models import Member

        Member.objects.filter(user=nameless).delete()

        def sign(author: User | None) -> str:
            return FeedbackComment(request=request, author=author, body="x").author_name

        def tagged(author: User | None) -> bool:
            return FeedbackComment(request=request, author=author, body="x").shows_staff_tag

        assert (tagged(request.user), tagged(named), tagged(nameless), tagged(None)) == (False, True, False, False)
        assert sign(request.user) == "Robin Vale"
        assert sign(named) == "Dana Reyes"
        assert sign(nameless) == "Past Lives"
        assert sign(None) == "Past Lives"

    def it_counts_a_comment_with_no_author_as_from_staff():
        request = FeedbackRequestFactory()

        assert FeedbackComment(request=request, author=None, body="x").is_from_staff is True

    def it_lists_the_thread_oldest_first(admin: User):
        request = FeedbackRequestFactory()
        first = request.add_comment(author=admin, body="First", photos=[])
        second = request.add_comment(author=request.user, body="Second", photos=[])

        [loaded] = FeedbackRequest.objects.sent_by(request.user)

        assert list(loaded.comments.all()) == [first, second]


def describe_a_reply_waits_for_commit():
    def it_stamps_member_replied_and_tells_the_webmasters_only_once_the_comment_commits(
        django_capture_on_commit_callbacks,
    ):
        _webmaster("webcommit")
        request = FeedbackRequestFactory()

        with django_capture_on_commit_callbacks() as callbacks:
            comment = request.add_comment(author=request.user, body="Later", photos=[])
            assert FeedbackRequest.objects.get(pk=request.pk).member_replied_at is None
            assert not Notification.objects.exists()
        for callback in callbacks:
            callback()

        stamped = FeedbackRequest.objects.get(pk=request.pk).member_replied_at
        assert stamped is not None and stamped >= comment.created_at
        assert Notification.objects.filter(trigger=FEEDBACK_MEMBER_REPLIED).count() == 1


def describe_an_admin_who_sent_the_request():
    @pytest.fixture
    def own(admin: User) -> FeedbackRequest:
        return FeedbackRequestFactory(user=admin)

    def it_treats_their_comment_as_the_senders_and_tells_the_other_webmasters(
        admin: User, own: FeedbackRequest, django_capture_on_commit_callbacks
    ):
        other = _webmaster("otherwm")

        with django_capture_on_commit_callbacks(execute=True):
            comment = own.add_comment(author=admin, body="Mine", photos=[])

        assert (comment.is_from_staff, comment.notified) == (False, True)
        assert list(Notification.objects.values_list("user", "trigger")) == [(other.pk, FEEDBACK_MEMBER_REPLIED)]

    def it_says_nobody_was_told_when_no_other_webmaster_exists(
        admin: User, own: FeedbackRequest, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            comment = own.add_comment(author=admin, body="Mine", photos=[])

        assert comment.notified is False
        assert not Notification.objects.exists()
        assert FeedbackRequest.objects.get(pk=own.pk).member_replied_at is not None

    def it_never_tells_themself_about_their_own_status_move(
        admin: User, own: FeedbackRequest, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            assert _update(own, admin, status=Status.PLANNED) is False

        assert own.status == Status.PLANNED
        assert not Notification.objects.exists()
        assert mail.outbox == []

    def it_sends_a_comment_with_their_move_to_the_other_webmasters(
        admin: User, own: FeedbackRequest, django_capture_on_commit_callbacks
    ):
        other = _webmaster("otherwm2")

        with django_capture_on_commit_callbacks(execute=True):
            assert _update(own, admin, status=Status.PLANNED, note="Zzmy own note") is True

        assert list(Notification.objects.values_list("user", "trigger")) == [(other.pk, FEEDBACK_MEMBER_REPLIED)]
        assert FeedbackRequest.objects.get(pk=own.pk).member_replied_at is not None


def describe_closing():
    @pytest.mark.parametrize(
        ("status", "closed"),
        [
            (Status.RECEIVED, False),
            (Status.BACKLOG, False),
            (Status.PLANNED, False),
            (Status.BUILDING, False),
            (Status.LIVE, True),
            (Status.NOT_PLANNED, True),
            (Status.NOT_A_BUG, True),
            (Status.CLOSED, True),
        ],
    )
    def it_says_which_statuses_are_closed(status: str, closed: bool):
        assert FeedbackRequestFactory.build(status=status).is_closed is closed

    def describe_not_a_bug():
        def it_closes_a_bug_report_with_its_comment_in_one_notice(admin: User):
            request = FeedbackRequestFactory(category=Category.BUG)

            assert request.mark_not_a_bug(actor=admin, comment="  Use the Book button on the equipment page.  ") is True

            assert request.status == Status.NOT_A_BUG
            assert _staff_comments(request) == ["Use the Book button on the equipment page."]
            [message] = mail.outbox
            assert message.subject == f"Your request: {request.subject} is closed as not a bug"
            assert "Use the Book button on the equipment page." in message.body
            assert len(_bells(request)) == 1
            assert not Notification.objects.filter(trigger=FEEDBACK_COMMENT_ADDED).exists()

        def it_refuses_without_a_comment(admin: User):
            request = FeedbackRequestFactory(category=Category.BUG)

            with pytest.raises(FeedbackRequestError, match="right way"):
                request.mark_not_a_bug(actor=admin, comment="   ")

            request.refresh_from_db()
            assert request.status == Status.RECEIVED
            assert mail.outbox == []

        @pytest.mark.parametrize(
            "comment", [FeedbackRequest.NOT_A_BUG_OPENER, "  " + FeedbackRequest.NOT_A_BUG_OPENER.strip() + "\n"]
        )
        def it_refuses_the_opener_left_unedited(admin: User, comment: str):
            request = FeedbackRequestFactory(category=Category.BUG)

            with pytest.raises(FeedbackRequestError, match="right way"):
                request.mark_not_a_bug(actor=admin, comment=comment)

            request.refresh_from_db()
            assert request.status == Status.RECEIVED
            assert request.comments.count() == 0
            assert mail.outbox == []

        def it_accepts_the_opener_once_finished(admin: User):
            request = FeedbackRequestFactory(category=Category.BUG)

            assert request.mark_not_a_bug(actor=admin, comment=FeedbackRequest.NOT_A_BUG_OPENER + "tap Book.") is True

        @pytest.mark.parametrize("category", [Category.FEATURE, Category.FEEDBACK])
        def it_refuses_anything_but_a_bug_report(admin: User, category: str):
            request = FeedbackRequestFactory(category=category)

            with pytest.raises(FeedbackRequestError):
                request.mark_not_a_bug(actor=admin, comment="How to do it.")

            assert request.status == Status.RECEIVED

        def it_offers_the_opener_the_admin_finishes():
            assert FeedbackRequest.NOT_A_BUG_OPENER.startswith("Thanks for reporting this.")

        def it_saves_again_on_not_a_bug_without_a_new_comment(admin: User):
            request = FeedbackRequestFactory(category=Category.BUG)
            request.mark_not_a_bug(actor=admin, comment="How.")

            assert _update(request, admin, status=Status.NOT_A_BUG, github="https://github.com/o/r/issues/9") is False

    def describe_close():
        @pytest.mark.parametrize("category", [Category.BUG, Category.FEATURE, Category.FEEDBACK])
        def it_closes_any_request_with_no_comment_and_tells_the_sender(admin: User, category: str):
            request = FeedbackRequestFactory(category=category)

            assert request.close(actor=admin, comment="") is True

            assert request.status == Status.CLOSED
            assert request.comments.count() == 0
            [message] = mail.outbox
            assert message.subject == f"Your request: {request.subject} is closed"

        def it_carries_an_optional_comment_in_the_same_notice(admin: User):
            request = FeedbackRequestFactory(category=Category.FEEDBACK)

            request.close(actor=admin, comment="Thanks, passed it to the council.")

            [message] = mail.outbox
            assert "Thanks, passed it to the council." in message.body
            assert len(_bells(request)) == 1

        def it_lets_general_feedback_move_back_to_received_keeping_the_thread(admin: User):
            request = FeedbackRequestFactory(category=Category.FEEDBACK)
            request.close(actor=admin, comment="Done.")

            assert _update(request, admin, status=Status.RECEIVED) is False

            assert request.status == Status.RECEIVED
            assert _staff_comments(request) == ["Done."]

    def describe_a_sender_reply_on_a_closed_request():
        def it_stays_closed_but_shows_under_member_replied_and_in_the_open_view(
            admin: User, django_capture_on_commit_callbacks
        ):
            request = FeedbackRequestFactory(category=Category.BUG)
            request.mark_not_a_bug(actor=admin, comment="How to.")
            assert list(FeedbackRequest.objects.open()) == []

            with django_capture_on_commit_callbacks(execute=True):
                request.add_comment(author=request.user, body="That did not work for me.", photos=[])

            request.refresh_from_db()
            assert request.status == Status.NOT_A_BUG
            assert request.has_member_reply is True
            assert list(FeedbackRequest.objects.open()) == [request]
            assert list(FeedbackRequest.objects.closed()) == [request]

    def describe_open_and_closed_views():
        def it_splits_requests_by_the_closed_statuses():
            waiting = FeedbackRequestFactory()
            building = FeedbackRequestFactory(status=Status.BUILDING)
            done = [FeedbackRequestFactory(status=status) for status in FeedbackRequest.CLOSED_STATUSES]

            assert set(FeedbackRequest.objects.open()) == {waiting, building}
            assert set(FeedbackRequest.objects.closed()) == set(done)

    def describe_the_release_job():
        @pytest.mark.parametrize(
            ("status", "why"), [(Status.NOT_A_BUG, "is closed as Not a bug"), (Status.CLOSED, "is Closed")]
        )
        def it_skips_a_closed_request_rather_than_flipping_it_live(status: str, why: str):
            request = FeedbackRequestFactory(category=Category.BUG, status=status)

            assert request.live_announcement_skip() == why


def describe_assign():
    """#1678: one person can be handed a request; assign is the one rule the page and the API share."""

    def _assigned_mail() -> list:
        return [message for message in mail.outbox if message.subject.startswith("Assigned to you:")]

    def it_assigns_and_emails_the_assignee_the_request(admin: User):
        request = FeedbackRequestFactory(subject="Wiki search finds nothing", message="Line one\nLine <two>")
        assignee = UserFactory(username="kbowner", email="kbowner@example.com")

        emailed = request.assign(assignee=assignee, actor=admin)

        assert emailed is True
        assert request.assignee == assignee
        assert FeedbackRequest.objects.get(pk=request.pk).assignee == assignee
        [message] = _assigned_mail()
        assert message.to == ["kbowner@example.com"]
        assert message.subject == "Assigned to you: Wiki search finds nothing"
        assert "Line one\nLine <two>" in message.body
        assert "No photos came with it." in message.body
        assert request.inbox_url in message.body
        html = message.alternatives[0][0]
        assert "Line &lt;two&gt;" in html
        [bell] = Notification.objects.filter(user=assignee, trigger=FEEDBACK_REQUEST_ASSIGNED)
        assert (bell.title, bell.body) == ("A request was assigned to you", "Wiki search finds nothing")

    @pytest.mark.parametrize(
        ("photos", "line"),
        [
            (1, "1 photo came with it. See it on the request page."),
            (3, "3 photos came with it. See them on the request page."),
        ],
    )
    def it_counts_the_photos_the_request_came_with(admin: User, photos: int, line: str):
        request = FeedbackRequest.submit(
            user=UserFactory(),
            category=Category.BUG,
            subject="Broken",
            message="See the shots",
            photos=[_photo(f"p{index}.png") for index in range(photos)],
        )

        request.assign(assignee=UserFactory(), actor=admin)

        [message] = _assigned_mail()
        assert line in message.body

    def it_sends_nothing_when_you_assign_yourself(admin: User):
        request = FeedbackRequestFactory()

        emailed = request.assign(assignee=admin, actor=admin)

        assert emailed is False
        assert request.assignee == admin
        assert _assigned_mail() == []
        assert not Notification.objects.filter(trigger=FEEDBACK_REQUEST_ASSIGNED).exists()

    def it_sends_nothing_when_the_same_person_is_assigned_again(admin: User):
        request = FeedbackRequestFactory()
        assignee = UserFactory()
        request.assign(assignee=assignee, actor=admin)

        emailed = request.assign(assignee=assignee, actor=admin)

        assert emailed is False
        assert len(_assigned_mail()) == 1

    def it_emails_the_new_person_on_a_reassign(admin: User):
        request = FeedbackRequestFactory()
        first = UserFactory(email="first@example.com")
        second = UserFactory(email="second@example.com")
        request.assign(assignee=first, actor=admin)

        emailed = request.assign(assignee=second, actor=admin)

        assert emailed is True
        assert request.assignee == second
        assert [message.to for message in _assigned_mail()] == [["first@example.com"], ["second@example.com"]]

    def it_unassigns_and_tells_nobody(admin: User):
        request = FeedbackRequestFactory()
        request.assign(assignee=UserFactory(), actor=admin)

        emailed = request.assign(assignee=None, actor=admin)

        assert emailed is False
        assert request.assignee is None
        assert FeedbackRequest.objects.get(pk=request.pk).assignee is None
        assert len(_assigned_mail()) == 1

    def it_labels_the_assignee_by_name_else_email(admin: User):
        request = FeedbackRequestFactory()
        assert request.assignee_label == ""
        assert request.is_assigned_to(admin) is False

        request.assign(assignee=admin, actor=admin)

        assert request.assignee_label == "inboxadmin@example.com"
        assert request.is_assigned_to(admin) is True


def describe_a_sender_reply_with_an_assignee():
    def it_tells_the_assignee_and_the_webmasters_one_notice_each(admin: User, django_capture_on_commit_callbacks):
        webmaster = _webmaster("replyweb")
        assignee = UserFactory(username="replyowner", email="replyowner@example.com")
        request = FeedbackRequestFactory()
        request.assign(assignee=assignee, actor=admin)

        with django_capture_on_commit_callbacks(execute=True):
            request.add_comment(author=request.user, body="Still broken", photos=[])

        told = sorted(Notification.objects.filter(trigger=FEEDBACK_MEMBER_REPLIED).values_list("user", flat=True))
        assert told == sorted([webmaster.pk, assignee.pk])

    def it_tells_an_assignee_who_is_a_webmaster_once(admin: User, django_capture_on_commit_callbacks):
        both = _webmaster("bothhats")
        request = FeedbackRequestFactory()
        request.assign(assignee=both, actor=admin)

        with django_capture_on_commit_callbacks(execute=True):
            request.add_comment(author=request.user, body="Hello", photos=[])

        assert list(Notification.objects.filter(trigger=FEEDBACK_MEMBER_REPLIED).values_list("user", flat=True)) == [
            both.pk
        ]
        assert [message.to for message in mail.outbox if "wrote back" in message.subject] == [[both.email]]

    def it_never_tells_an_assignee_who_sent_the_request_about_their_own_reply(
        admin: User, django_capture_on_commit_callbacks
    ):
        request = FeedbackRequestFactory()
        request.assign(assignee=request.user, actor=admin)

        with django_capture_on_commit_callbacks(execute=True):
            request.add_comment(author=request.user, body="Me", photos=[])

        assert not Notification.objects.filter(trigger=FEEDBACK_MEMBER_REPLIED).exists()
