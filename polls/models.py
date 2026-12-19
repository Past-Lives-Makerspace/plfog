"""Polls (#708, back in #925): someone asks one question, members pick one answer, and it closes on a date.

A poll is site wide (``guild`` blank, posted by an admin, shown on Home) or a guild's (posted by
that guild's leads, staff or an admin, shown on the guild's Polls tab). A poll is open
exactly while ``opens_at <= now < closes_at``, so it closes on its own and nothing has to run for
that; Close now moves ``closes_at`` to now. Only one poll is open at a time in each scope (site
wide, or one guild). No new ones are posted since #1764: every New Poll makes an email poll, and these
stay for the votes already cast and any poll still open. A member votes once per poll, held by a database
constraint: by picking an answer, or (#925 part 3, where the poll allows it) by writing their own.
A picked answer is a count and never shown by name; a written one is listed under the counts with
the member's name or "Anonymous", as they chose. Nothing here notifies anyone.

Email polls (#1142) are a separate feature at the end of this module: a poll of up to ten
questions sent from Email Members, carried by an ``AnnouncementDraft`` of kind Poll.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.core import signing
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Exists, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

if TYPE_CHECKING:
    from django.core.paginator import Page

    from membership.models import AnnouncementDraft, Guild, Member

logger = logging.getLogger(__name__)


class RunLength(models.IntegerChoices):
    """How long a poll runs, as the New Poll composer's Runs for chips offer it (#925)."""

    ONE_DAY = 1, "1 day"
    THREE_DAYS = 3, "3 days"
    ONE_WEEK = 7, "1 week"
    TWO_WEEKS = 14, "2 weeks"
    THIRTY_DAYS = 30, "30 days"


def closes_label(moment: datetime) -> str:
    """A closing time in Portland: ``Tue, Oct 13 at 2:11 PM``. The composer's live line writes the same."""
    local = timezone.localtime(moment)
    return f"{local:%a}, {local:%b} {local.day} at {local.hour % 12 or 12}:{local.minute:02d} {local:%p}"


QUESTION_MAX_LENGTH = 200
ANSWER_MAX_LENGTH = 120
#: What results show in place of the name of a member who posted a written answer anonymously.
ANONYMOUS = "Anonymous"


class VoteRefusedError(Exception):
    """A vote that cannot count; the message is written for the member."""


class PollClosedError(VoteRefusedError):
    """The poll is not open: it has closed, or has not opened yet."""


class AlreadyVotedError(VoteRefusedError):
    """This member already voted in this poll; votes cannot change."""


class NotAVoterError(VoteRefusedError):
    """The account has no member, or is a guest (#691) or former member."""


class InvalidAnswerError(VoteRefusedError):
    """Neither or both of a picked and a written answer, a written one this poll does not take, or one too long."""


@dataclass(frozen=True)
class WrittenAnswer:
    """One written answer as results show it (#925 part 3): its text and who wrote it, or "Anonymous".

    Built only by :meth:`from_vote`, which reads the member's name only when the vote is not
    anonymous, so an anonymous author's name never reaches a template, attribute or response.
    """

    text: str
    author: str
    is_mine: bool

    @classmethod
    def from_vote(cls, vote: PollVote, viewer: Member | None) -> WrittenAnswer:
        """The answer for ``viewer``, marked as theirs when they wrote it."""
        author = ANONYMOUS if vote.anonymous else vote.member.display_name
        return cls(text=vote.write_in, author=author, is_mine=viewer is not None and vote.member_id == viewer.pk)


@dataclass(frozen=True)
class ChoiceResult:
    """One answer's tally: its text, its votes and its share of the total, rounded."""

    pk: int
    text: str
    votes: int
    percent: int


class PollQuerySet(models.QuerySet["Poll"]):
    def open_at(self, now: datetime) -> PollQuerySet:
        """Polls open at ``now``: opened, and not yet at their closing time."""
        return self.filter(opens_at__lte=now, closes_at__gt=now)

    def closed_at(self, now: datetime) -> PollQuerySet:
        """Polls whose closing time has passed by ``now``."""
        return self.filter(closes_at__lte=now)

    def site_wide(self) -> PollQuerySet:
        """Polls asked of the whole makerspace: no guild."""
        return self.filter(guild__isnull=True)

    def for_guild(self, guild: Guild) -> PollQuerySet:
        """One guild's polls."""
        return self.filter(guild=guild)

    def open_poll(self, now: datetime) -> Poll | None:
        """The one poll open at ``now``, or None. One query."""
        return self.open_at(now).first()

    def with_totals(self) -> PollQuerySet:
        """Annotate ``total_votes`` and ``top_answer`` (the most chosen answer, blank with no votes).

        A tie goes to the answer listed first. Both are computed in the one query.
        """
        top = (
            PollChoice.objects.filter(poll=OuterRef("pk"))
            .annotate(vote_count=Count("votes"))
            .filter(vote_count__gt=0)
            .order_by("-vote_count", "position")
            .values("text")[:1]
        )
        return self.annotate(total_votes=Count("votes", distinct=True), top_answer=Subquery(top))


class Poll(models.Model):
    """One question with two to six answers, open for a set number of days."""

    question = models.CharField(max_length=QUESTION_MAX_LENGTH, help_text="What members are asked, in plain words.")
    opens_at = models.DateTimeField(help_text="When members can start voting.")
    closes_at = models.DateTimeField(help_text="When voting ends. Close now sets it to the moment the admin closed it.")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The admin who posted the poll.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the poll was posted.")
    guild = models.ForeignKey(
        "membership.Guild",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="polls",
        help_text="The guild that asked, shown on its Polls tab. Blank for a site wide poll on Home.",
    )
    allows_write_in = models.BooleanField(
        default=False,
        help_text="Members may write their own answer instead of picking one (#925 part 3). Set when posted.",
    )

    objects = PollQuerySet.as_manager()

    class Meta:
        ordering = ["-opens_at"]
        constraints = [
            models.CheckConstraint(condition=Q(closes_at__gte=models.F("opens_at")), name="poll_closes_after_opens"),
        ]
        indexes = [models.Index(fields=["closes_at", "opens_at"], name="poll_window_idx")]

    def __str__(self) -> str:
        return self.question

    @property
    def closes_label(self) -> str:
        """When voting ends, in Portland time: ``Tue, Oct 13 at 2:11 PM``."""
        return closes_label(self.closes_at)

    def is_open(self, now: datetime) -> bool:
        """Whether members can vote at ``now``."""
        return self.opens_at <= now < self.closes_at

    def close(self, now: datetime) -> None:
        """End voting at ``now`` (Close now). A poll already closed keeps its closing time."""
        if self.is_open(now):
            self.closes_at = now
            self.save(update_fields=["closes_at"])

    def results(self) -> list[ChoiceResult]:
        """Every answer in order with its votes and percent of all votes (written ones too), in two queries."""
        written = self.votes.filter(choice__isnull=True).count()
        return tally(self.choices.annotate(vote_count=Count("votes")).order_by("position"), written=written)

    def written_answers(self, viewer: Member | None = None) -> list[WrittenAnswer]:
        """The written answers, oldest first, each with its author or "Anonymous" (one query, none without write-ins)."""
        if not self.allows_write_in:
            return []
        return [WrittenAnswer.from_vote(vote, viewer) for vote in self.votes.written().select_related("member")]

    def vote(
        self,
        *,
        member: Member | None,
        now: datetime,
        choice_pk: int | None = None,
        write_in: str = "",
        anonymous: bool = True,
    ) -> PollVote:
        """Record ``member``'s one vote: the single way a vote is cast.

        Exactly one of ``choice_pk`` (a picked answer) and ``write_in`` (their own words, where
        the poll allows it; ``anonymous`` decides whether results show their name). Goes through
        ``PollVote.save`` (never a bulk insert), so the cross-poll guard runs, and turns the
        one-vote constraint's race into :class:`AlreadyVotedError`, not a 500.

        Raises:
            NotAVoterError: No member, a guest or a former member.
            PollClosedError: The poll is not open at ``now``.
            InvalidAnswerError: Neither or both answers, a written answer this poll does not take,
                or one longer than ``ANSWER_MAX_LENGTH``.
            AlreadyVotedError: This member already voted here.
            PollChoice.DoesNotExist: ``choice_pk`` is not an answer to this poll.
        """
        if not can_vote(member):
            raise NotAVoterError("Polls are for members.")
        assert member is not None  # can_vote refused None
        if not self.is_open(now):
            raise PollClosedError("This poll has closed.")
        written = write_in.strip()
        if (choice_pk is None) == (not written):
            raise InvalidAnswerError("Pick an answer or write your own.")
        if written and not self.allows_write_in:
            raise InvalidAnswerError("This poll takes picked answers only.")
        if len(written) > ANSWER_MAX_LENGTH:
            raise InvalidAnswerError(f"Keep your answer to {ANSWER_MAX_LENGTH} characters or fewer.")
        vote = PollVote(poll=self, member=member, write_in=written, anonymous=anonymous)
        if choice_pk is not None:
            vote.choice = self.choices.get(pk=choice_pk)
        try:
            with transaction.atomic():
                vote.save()
        except IntegrityError as error:
            raise AlreadyVotedError("You already voted in this poll.") from error
        return vote


class PollChoice(models.Model):
    """One answer to a poll, in the order the admin wrote them."""

    poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name="choices", help_text="The poll this answers.")
    text = models.CharField(max_length=ANSWER_MAX_LENGTH, help_text="The answer as members see it.")
    position = models.PositiveSmallIntegerField(help_text="Its place in the list, from 0.")

    class Meta:
        ordering = ["poll", "position"]
        constraints = [models.UniqueConstraint(fields=["poll", "position"], name="pollchoice_one_per_position")]

    def __str__(self) -> str:
        return self.text


class PollVoteQuerySet(models.QuerySet["PollVote"]):
    def written(self) -> PollVoteQuerySet:
        """Written answers (#925 part 3), oldest first."""
        return self.filter(choice__isnull=True).order_by("created_at", "pk")


class PollVote(models.Model):
    """A member's one answer to one poll: a picked answer, counted and never shown by name, or a written one.

    A written answer (#925 part 3) is listed under the counts with the member's name, or
    "Anonymous" when ``anonymous`` is set. A vote has exactly one of ``choice`` and ``write_in``.
    """

    poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name="votes", help_text="The poll voted in.")
    choice = models.ForeignKey(
        PollChoice,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="votes",
        help_text="The answer picked. Blank for a written answer.",
    )
    write_in = models.CharField(
        max_length=ANSWER_MAX_LENGTH,
        blank=True,
        default="",
        help_text="The member's own answer, where the poll allows it. Blank for a picked answer.",
    )
    anonymous = models.BooleanField(
        default=True,
        help_text="Show a written answer as Anonymous rather than with the member's name.",
    )
    member = models.ForeignKey(
        "membership.Member", on_delete=models.CASCADE, related_name="poll_votes", help_text="Who voted."
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the vote was cast.")

    objects = PollVoteQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["poll", "member"], name="pollvote_one_per_member"),
            models.CheckConstraint(
                condition=(Q(choice__isnull=False) & Q(write_in="")) | (Q(choice__isnull=True) & ~Q(write_in="")),
                name="pollvote_choice_xor_write_in",
            ),
        ]

    def __str__(self) -> str:
        return f"Vote in poll {self.poll_id}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Take the poll from the choice, refusing a choice from another poll.

        ``poll`` is kept beside ``choice`` because the one-vote-per-member constraint needs it,
        so the two must never disagree. A written answer has no choice and keeps its poll.

        Raises:
            ValueError: ``poll`` is set and is not the choice's poll.
        """
        choice = self.choice
        if choice is not None:
            if self.poll_id is None:
                self.poll_id = choice.poll_id
            elif self.poll_id != choice.poll_id:
                raise ValueError(f"Answer {choice.pk} belongs to poll {choice.poll_id}, not poll {self.poll_id}.")
        super().save(*args, **kwargs)


def tally(choices: models.QuerySet[PollChoice] | list[PollChoice], written: int = 0) -> list[ChoiceResult]:
    """Turn choices annotated with ``vote_count`` into results whose percents use the poll's total.

    The total counts ``written`` answers too, so a picked answer's percent is its share of every vote.
    """
    rows = list(choices)
    total = sum(row.vote_count for row in rows) + written  # type: ignore[attr-defined]
    return [
        ChoiceResult(
            pk=row.pk,
            text=row.text,
            votes=row.vote_count,  # type: ignore[attr-defined]
            percent=round(100 * row.vote_count / total) if total else 0,  # type: ignore[attr-defined]
        )
        for row in rows
    ]


def can_vote(member: Member | None) -> bool:
    """Whether this account may vote: the Spotlight's audience (``hub.spotlight.sees_spotlight``).

    A member record that is not a guest (#691) or a former member. One rule, kept in one place.
    """
    from hub.spotlight import sees_spotlight

    return sees_spotlight(member)


@dataclass(frozen=True)
class PollCard:
    """One poll as one member sees it: the tally, the written answers, their own answer, and whether to offer choices.

    Built for a page of polls at once by :meth:`for_polls`, so a page costs two queries however
    many polls it shows, and a third when any of them takes written answers. The same card
    renders on Home, a guild's Polls tab and Past Polls.
    """

    poll: Poll
    results: list[ChoiceResult]
    my_choice_pk: int | None
    is_open: bool
    can_vote: bool
    has_voted: bool = False
    written: tuple[WrittenAnswer, ...] = ()

    @property
    def total_votes(self) -> int:
        """Votes cast in this poll, written answers included."""
        return sum(result.votes for result in self.results) + len(self.written)

    @property
    def shows_choices(self) -> bool:
        """Offer the answers as buttons: open, a voter, and not voted yet. Otherwise show results."""
        return self.is_open and self.can_vote and not self.has_voted

    @property
    def offers_write_in(self) -> bool:
        """Offer the write your own box beside the answers, where the poll allows it."""
        return self.shows_choices and self.poll.allows_write_in

    @classmethod
    def for_polls(cls, polls: list[Poll], member: Member | None, now: datetime) -> list[PollCard]:
        """Cards for ``polls`` in their order.

        One query for every tally, one for this member's votes, and one for the written answers
        of the polls that take them (none when no poll does).
        """
        ids = [poll.pk for poll in polls]
        rows = (
            PollChoice.objects.filter(poll_id__in=ids).annotate(vote_count=Count("votes")).order_by("poll", "position")
        )
        by_poll: dict[int, list[PollChoice]] = {pk: [] for pk in ids}
        for row in rows:
            by_poll[row.poll_id].append(row)
        mine: dict[int, int | None] = {}
        if member is not None:
            mine = dict(PollVote.objects.filter(member=member, poll_id__in=ids).values_list("poll_id", "choice_id"))
        written: dict[int, list[WrittenAnswer]] = {pk: [] for pk in ids}
        write_in_ids = [poll.pk for poll in polls if poll.allows_write_in]
        if write_in_ids:
            for vote in PollVote.objects.filter(poll_id__in=write_in_ids).written().select_related("member"):
                written[vote.poll_id].append(WrittenAnswer.from_vote(vote, member))
        voter = can_vote(member)
        return [
            cls(
                poll=poll,
                results=tally(by_poll[poll.pk], written=len(written[poll.pk])),
                my_choice_pk=mine.get(poll.pk),
                is_open=poll.is_open(now),
                can_vote=voter,
                has_voted=poll.pk in mine,
                written=tuple(written[poll.pk]),
            )
            for poll in polls
        ]

    @classmethod
    def for_poll(cls, poll: Poll, member: Member | None, now: datetime) -> PollCard:
        """One poll's card."""
        return cls.for_polls([poll], member, now)[0]

    @classmethod
    def open_for(cls, member: Member | None, now: datetime) -> PollCard | None:
        """The open site wide poll's card for Home, or None (one query, three with one open)."""
        poll = Poll.objects.site_wide().open_poll(now)
        return None if poll is None else cls.for_poll(poll, member, now)


@dataclass(frozen=True)
class GuildPolls:
    """A guild's Polls tab (#925 part 2, #1764): its email polls, open then past, and its old one-question polls.

    No old poll is posted since #1764; one still open keeps its vote card, the rest show read-only.
    """

    open: PollCard | None
    past: list[PollCard]
    email_open: list[EmailPollRow] = field(default_factory=list)
    email_past: list[EmailPollRow] = field(default_factory=list)

    def __bool__(self) -> bool:
        """Whether the guild has any poll at all."""
        return self.open is not None or bool(self.past) or bool(self.email_open) or bool(self.email_past)

    @classmethod
    def load(cls, guild: Guild, member: Member | None, now: datetime, *, is_sender: bool = False) -> GuildPolls:
        """The tab for ``member``; ``is_sender`` (lead, staff, admins) adds "N of M answered" to each email poll.

        Two queries for the polls of both kinds, and two more for the old ones' cards when it has any.
        """
        polls = list(Poll.objects.for_guild(guild))
        cards = PollCard.for_polls(polls, member, now) if polls else []
        open_cards = [card for card in cards if card.is_open]
        emailed = EmailPoll.objects.for_guild(guild).with_viewer(member)
        if is_sender:
            emailed = emailed.with_counts()
        rows = [EmailPollRow.for_poll(poll, member, now, is_sender=is_sender) for poll in emailed]
        return cls(
            open=open_cards[0] if open_cards else None,
            past=[card for card in cards if not card.is_open],
            email_open=sorted((row for row in rows if row.is_open), key=lambda row: (row.poll.closes_at, row.poll.pk)),
            email_past=[row for row in rows if not row.is_open],
        )


# Email polls (#1142): a poll of up to ten questions sent from Email Members to any audience it
# emails. It rides on an AnnouncementDraft whose ``kind`` is Poll (the draft holds the title, the
# audience and the send); these tables hold the questions, who it was sent to and their answers.

MAX_QUESTIONS = 10
MIN_OPTIONS = 2
MAX_OPTIONS = 4
INTRO_MAX_LENGTH = 500
OPEN_ANSWER_MAX_LENGTH = 2000
_ANSWER_TOKEN_SALT = "polls.email-poll-answer"
#: A mailing list address's own link (#1764 AC10) signs with its own salt, so it can never pass as a member's.
_ADDRESS_TOKEN_SALT = "polls.email-poll-address"
#: What a member outside the audience reads on the plain link of an audience only poll.
DIFFERENT_GROUP = "This poll was sent to a different group."
POLL_CLOSED = "This poll has closed."
#: The event each recipient's go-live email is emitted under (#1142 part 2).
EMAIL_POLL_LIVE = "polls.email_poll_live"
#: The one reminder to recipients who have not answered (#1142 part 4).
EMAIL_POLL_REMINDER = "polls.email_poll_reminder"
#: The member announcement email switch the poll emails follow besides their own.
_ANNOUNCEMENT_EVENT = "site_announcement"
#: What a submission with every question left blank reads: a response always holds an answer.
NO_ANSWERS = "Answer at least one question."
BAD_LINK = "This link is not valid."
#: What a member who answered reads in place of a mailing list address in Full results (#1764):
#: only the poll's senders and admins see the address itself.
MAILING_LIST_GUEST = "Mailing list guest"
#: The token in a test email's Answer the Poll link (#1764 AC7): it names no poll and answers nothing.
TEST_LINK_TOKEN = "test"


#: One question's answer as :meth:`EmailPoll.answer` takes it: written text, or the option picked
#: (an int or a string of digits) or a list of them.
Given = str | int | list[int | str]


class ReminderLead(models.IntegerChoices):
    """How long before closing an email poll's one reminder goes out (#1142)."""

    ONE_DAY = 1, "1 day before closing"
    TWO_DAYS = 2, "2 days before closing"
    THREE_DAYS = 3, "3 days before closing"


class ResultsLevel(models.TextChoices):
    """How much of an email poll's results a viewer sees (#1142 AC14)."""

    NONE = "none", "None"
    TOTALS = "totals", "Totals"
    FULL = "full", "Full"


class QuestionKind(models.TextChoices):
    """What kind of answer an email poll question takes (#1142)."""

    OPEN = "open", "Open-ended"
    PICK_ONE = "one", "Pick one"
    PICK_ANY = "any", "Pick any"


class BadPollLinkError(Exception):
    """An emailed poll link that is tampered, names no recipient, or whose poll has closed."""


class AnswerRefusedError(Exception):
    """Answers that cannot be saved; the message is written for the member."""


@dataclass(frozen=True)
class QuestionSpec:
    """One question as the composer hands it over: its text, its kind and, for a pick kind, its options."""

    text: str
    kind: str
    options: tuple[str, ...] = ()
    write_in: str = ""

    @property
    def filled_options(self) -> list[str]:
        """The options with text, stripped, in order: a blank option row is not an option."""
        return [text for text in (option.strip() for option in self.options) if text]

    @property
    def write_in_label(self) -> str:
        """The write-in option's name (#1142 AC13), stripped; blank when the question has none."""
        return self.write_in.strip()

    @property
    def option_count(self) -> int:
        """The options members choose from, the write-in included: the number held to 2 to 4."""
        return len(self.filled_options) + (1 if self.write_in_label else 0)


@dataclass(frozen=True)
class PollDraft:
    """A poll as the Email Members composer hands it over (#1142 part 3): its settings and questions."""

    title: str
    intro: str
    run_days: int
    send_email: bool
    remind_days_before: int | None
    audience_only: bool
    questions: list[QuestionSpec]
    public_results: bool = False

    @property
    def signature(self) -> list[tuple[str, str, tuple[str, ...]]]:
        """The questions as a repeat is compared on: text, kind and options in order, as they are stored."""
        return [
            question_signature(spec.text, spec.kind, _signed_options(spec.filled_options, spec.write_in_label))
            for spec in self.questions
        ]

    def send_test(self, *, to: str, first_name: str, now: datetime) -> None:
        """Email ``to`` this poll's go-live email as it will look (#1764 AC7), without saving anything.

        The same templates and subject as :meth:`EmailPoll.deliver`; its Answer the Poll link
        carries :data:`TEST_LINK_TOKEN`, which opens a page saying it was a test and answers nothing.
        """
        from django.urls import reverse

        from core.email import send
        from core.events.senders import email_shell_message
        from core.urls_util import member_absolute_url

        title = self.title.strip()
        message = email_shell_message(
            event_key=EMAIL_POLL_LIVE,
            subject=f"Poll: {title}",
            text_template="polls/emails/email_poll_live.txt",
            html_template="polls/emails/email_poll_live.html",
            template_context={
                "first_name": first_name,
                "title": title,
                "intro": self.intro.strip(),
                "question_count": len(self.questions),
                "closes_label": closes_label(now + timedelta(days=self.run_days)),
                "answer_url": member_absolute_url(reverse("polls:email_poll_link", args=[TEST_LINK_TOKEN])),
                "polls_url": member_absolute_url(reverse("polls:mine")),
            },
        )
        send(
            to=to,
            subject=message.title,
            trigger_kind="email_poll.test",
            text_body=message.body,
            html_body=message.html_body,
            best_effort=True,
        )

    def apply_to(self, draft: AnnouncementDraft) -> None:
        """Make ``draft`` this poll's row, unsaved: kind Poll, its title, and every email only channel off."""
        from membership.models import AnnouncementDraft, GuildAnnouncement

        draft.kind = AnnouncementDraft.Kind.POLL
        draft.title = self.title.strip()
        draft.body = ""
        draft.send_email = self.send_email
        draft.push_enabled = False
        draft.discord_enabled = False
        draft.discord_channel = GuildAnnouncement.DiscordChannel.NONE
        draft.mention = AnnouncementDraft.Mention.NONE
        draft.discord_post_as_me = False
        draft.mark_as_urgent = False
        draft.expires_at = None


def _signed_options(options: list[str], write_in: str) -> list[str]:
    """Options as a signature lists them: the write-in last, marked, so it never matches a plain option."""
    return [*options, f"write-in: {write_in}"] if write_in else options


def question_signature(text: str, kind: str, options: list[str]) -> tuple[str, str, tuple[str, ...]]:
    """One question as two polls are compared (#1142): its text, its kind and its options, open-ended keeping none."""
    return (text.strip(), kind, () if kind == QuestionKind.OPEN else tuple(options))


def validate_questions(specs: list[QuestionSpec]) -> None:
    """Refuse a question list an email poll cannot send.

    Raises:
        ValueError: No questions or more than ``MAX_QUESTIONS``, a blank or too long question, an
            unknown kind, a pick question without 2 to 4 filled options (blank rows are dropped,
            not counted), an option too long, or an open-ended question carrying a filled option.
    """
    if not specs:
        raise ValueError("Add at least one question.")
    if len(specs) > MAX_QUESTIONS:
        raise ValueError(f"A poll has at most {MAX_QUESTIONS} questions.")
    for number, spec in enumerate(specs, start=1):
        _validate_question(number, spec)


def _validate_question(number: int, spec: QuestionSpec) -> None:
    """Refuse one question, named by its ``number`` from 1 (see :func:`validate_questions`).

    Raises:
        ValueError: As :func:`validate_questions` describes, for this question.
    """
    text = spec.text.strip()
    if not text:
        raise ValueError(f"Question {number} needs its text.")
    if len(text) > QUESTION_MAX_LENGTH:
        raise ValueError(f"Question {number} is longer than {QUESTION_MAX_LENGTH} characters.")
    if spec.kind not in QuestionKind.values:
        raise ValueError(f"Question {number} has an unknown kind: {spec.kind!r}.")
    options = spec.filled_options
    if spec.kind == QuestionKind.OPEN:
        if options or spec.write_in_label:
            raise ValueError(f"Question {number} is open-ended and takes no options.")
        return
    if not MIN_OPTIONS <= spec.option_count <= MAX_OPTIONS:
        raise ValueError(
            f"Question {number} needs {MIN_OPTIONS} to {MAX_OPTIONS} filled options, the write-in included."
        )
    if any(len(option) > ANSWER_MAX_LENGTH for option in [*options, spec.write_in_label]):
        raise ValueError(f"An option in question {number} is longer than {ANSWER_MAX_LENGTH} characters.")


class EmailPollQuerySet(models.QuerySet["EmailPoll"]):
    def sent(self) -> EmailPollQuerySet:
        """Polls that went live (Send stamped their window)."""
        return self.filter(opens_at__isnull=False)

    def open_at(self, now: datetime) -> EmailPollQuerySet:
        """Polls open at ``now``."""
        return self.filter(opens_at__lte=now, closes_at__gt=now)

    def sent_to(self, member: Member) -> EmailPollQuerySet:
        """Polls sent to ``member``."""
        return self.filter(recipients__member=member)

    def listed_for(self, member: Member) -> EmailPollQuerySet:
        """The Polls page: every poll sent to ``member``, newest first, each with ``answered`` annotated."""
        answered = EmailPollResponse.objects.filter(poll=OuterRef("pk"), member=member)
        return (
            self.sent_to(member)
            .select_related("draft")
            .annotate(answered=Exists(answered))
            .order_by("-opens_at", "-pk")
        )

    def for_guild(self, guild: Guild) -> EmailPollQuerySet:
        """Sent polls whose audience is ``guild`` (#1764): its Polls tab."""
        from membership.models import AnnouncementDraft

        return self.sent().filter(draft__audience=AnnouncementDraft.Audience.GUILD, draft__guild=guild)

    def site_wide(self) -> EmailPollQuerySet:
        """Sent polls to Everyone (#1764): Home's Poll block."""
        from membership.models import AnnouncementDraft

        return self.sent().filter(draft__audience=AnnouncementDraft.Audience.SITE)

    def on_past_polls(self, now: datetime) -> EmailPollQuerySet:
        """Polls to Everyone or to a guild closed by ``now`` (#1764): Past Polls lists them beside the old ones."""
        from membership.models import AnnouncementDraft

        audiences = [AnnouncementDraft.Audience.SITE, AnnouncementDraft.Audience.GUILD]
        return self.sent().filter(closes_at__lte=now, draft__audience__in=audiences)

    def with_viewer(self, member: Member | None) -> EmailPollQuerySet:
        """Annotate ``answered`` and ``received`` for ``member`` (both false with none), and ``question_count``.

        What :class:`EmailPollRow` reads, so a list of rows costs this one query.
        """
        if member is None:
            flags: dict[str, Value | Exists] = {"answered": Value(False), "received": Value(False)}
        else:
            flags = {
                "answered": Exists(EmailPollResponse.objects.filter(poll=OuterRef("pk"), member=member)),
                "received": Exists(EmailPollRecipient.objects.filter(poll=OuterRef("pk"), member=member)),
            }
        questions = (
            EmailPollQuestion.objects.filter(poll=OuterRef("pk")).values("poll").annotate(n=Count("pk")).values("n")
        )
        return self.select_related("draft").annotate(**flags, question_count=Coalesce(Subquery(questions), 0))

    def awaiting_answer(self, member: Member, now: datetime) -> EmailPollQuerySet:
        """Home's Needs Attention (#1142 part 4): open polls sent to ``member`` they have not answered, closing soonest first."""
        answered = EmailPollResponse.objects.filter(poll=OuterRef("pk"), member=member)
        return (
            self.open_at(now)
            .sent_to(member)
            .exclude(Exists(answered))
            .select_related("draft")
            .order_by("closes_at", "pk")
        )

    def with_counts(self) -> EmailPollQuerySet:
        """Annotate ``sent_count`` (recipients) and ``answered_count`` (responses), in the one query."""
        sent = EmailPollRecipient.objects.filter(poll=OuterRef("pk")).values("poll").annotate(n=Count("pk")).values("n")
        answered = (
            EmailPollResponse.objects.filter(poll=OuterRef("pk")).values("poll").annotate(n=Count("pk")).values("n")
        )
        return self.annotate(sent_count=Coalesce(Subquery(sent), 0), answered_count=Coalesce(Subquery(answered), 0))

    def results_due(self, now: datetime) -> EmailPollQuerySet:
        """Polls closed by ``now`` whose results email draft has not been made (#1142 AC15)."""
        return self.sent().filter(closes_at__lte=now, results_drafted_at__isnull=True)

    def reminders_due(self, now: datetime) -> EmailPollQuerySet:
        """Open polls whose reminder time has come and whose reminder has not gone out."""
        return self.open_at(now).filter(remind_at__lte=now, reminder_sent_at__isnull=True)


class EmailPoll(models.Model):
    """A poll of up to ten questions sent from Email Members (#1142).

    Its title, audience, sender and send belong to its :class:`~membership.models.AnnouncementDraft`
    (``kind`` Poll), so drafts, audiences and the site queue work as they do for an email. It opens
    at Send (:meth:`open`) and closes on its own after ``run_days``; nothing can close it early.
    """

    draft = models.OneToOneField(
        "membership.AnnouncementDraft",
        on_delete=models.CASCADE,
        related_name="poll",
        help_text="The Email Members row that carries this poll's title, audience, sender and send.",
    )
    intro = models.TextField(
        max_length=INTRO_MAX_LENGTH,
        blank=True,
        default="",
        help_text="An optional short note above the questions and in the email.",
    )
    run_days = models.PositiveSmallIntegerField(
        choices=RunLength.choices,
        default=RunLength.ONE_WEEK,
        help_text="How many days the poll stays open after Send.",
    )
    remind_days_before = models.PositiveSmallIntegerField(
        choices=ReminderLead.choices,
        null=True,
        blank=True,
        help_text="Days before closing to remind recipients who have not answered. Blank sends no reminder.",
    )
    audience_only = models.BooleanField(
        default=False,
        help_text="Only the people it was sent to may answer through the plain link.",
    )
    public_results = models.BooleanField(
        default=False,
        db_default=False,
        help_text=(
            "Any signed in member may see the pick totals (#1142). Written answers, write-in text and who "
            "picked what stay with the senders and admins."
        ),
    )
    results_drafted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the results email draft was made after it closed. Blank until then; it is made once.",
    )
    opens_at = models.DateTimeField(null=True, blank=True, help_text="When Send opened it. Blank while a draft.")
    closes_at = models.DateTimeField(null=True, blank=True, help_text="When answering ends. Blank while a draft.")
    remind_at = models.DateTimeField(
        null=True, blank=True, help_text="When the reminder is due, set at Send. Blank with no reminder."
    )
    reminder_sent_at = models.DateTimeField(
        null=True, blank=True, help_text="When the reminder went out. Blank until it does."
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the poll was first saved.")

    objects = EmailPollQuerySet.as_manager()

    class Meta:
        ordering = ["-opens_at", "-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(opens_at__isnull=True) | Q(closes_at__gt=models.F("opens_at")),
                name="emailpoll_closes_after_opens",
            ),
            models.CheckConstraint(
                condition=Q(remind_days_before__isnull=True) | Q(remind_days_before__lt=models.F("run_days")),
                name="emailpoll_remind_in_run",
            ),
        ]
        indexes = [
            models.Index(fields=["closes_at", "opens_at"], name="emailpoll_window_idx"),
            models.Index(fields=["remind_at"], name="emailpoll_remind_idx"),
        ]

    def __str__(self) -> str:
        return self.draft.title

    @property
    def is_sent(self) -> bool:
        """Whether Send has opened it."""
        return self.opens_at is not None

    def is_open(self, now: datetime) -> bool:
        """Whether members can answer at ``now``."""
        if self.opens_at is None or self.closes_at is None:
            return False
        return self.opens_at <= now < self.closes_at

    @property
    def closes_label(self) -> str:
        """When answering ends, in Portland time.

        Raises:
            ValueError: The poll has not been sent, so it has no closing time.
        """
        if self.closes_at is None:
            raise ValueError("A poll has no closing time until it is sent.")
        return closes_label(self.closes_at)

    @classmethod
    def save_for_draft(cls, draft: AnnouncementDraft, data: PollDraft) -> EmailPoll:
        """Write ``draft``'s poll from the composer: its settings and questions, creating it the first time.

        Raises:
            ValueError: The draft's poll was sent, or :func:`validate_questions` refuses the questions.
        """
        poll, _created = cls.objects.get_or_create(draft=draft)
        poll.intro = data.intro.strip()
        poll.run_days = data.run_days
        poll.remind_days_before = data.remind_days_before
        poll.audience_only = data.audience_only
        poll.public_results = data.public_results
        poll.save(update_fields=["intro", "run_days", "remind_days_before", "audience_only", "public_results"])
        poll.replace_questions(data.questions)
        return poll

    @property
    def signature(self) -> list[tuple[str, str, tuple[str, ...]]]:
        """The saved questions as :attr:`PollDraft.signature` reads a composed one, in two queries."""
        return [
            question_signature(
                question.text,
                question.kind,
                _signed_options(
                    [option.text for option in question.options.all() if not option.is_write_in],
                    next((option.text for option in question.options.all() if option.is_write_in), ""),
                ),
            )
            for question in self.questions.prefetch_related("options")
        ]

    def replace_questions(self, specs: list[QuestionSpec]) -> None:
        """Save ``specs`` as this draft poll's questions, in order, replacing any it had.

        Raises:
            ValueError: The poll was sent (its questions are fixed), or :func:`validate_questions` refuses.
        """
        if self.is_sent:
            raise ValueError("A sent poll's questions cannot change.")
        validate_questions(specs)
        with transaction.atomic():
            self.questions.all().delete()
            questions = EmailPollQuestion.objects.bulk_create(
                EmailPollQuestion(poll=self, position=position, text=spec.text.strip(), kind=spec.kind)
                for position, spec in enumerate(specs)
            )
            EmailPollOption.objects.bulk_create(
                EmailPollOption(question=question, position=position, text=text, is_write_in=is_write_in)
                for question, spec in zip(questions, specs, strict=True)
                for position, (text, is_write_in) in enumerate(_option_rows(spec))
            )

    def open(self, now: datetime) -> None:
        """Open the poll at ``now`` (Send): it closes ``run_days`` later, and the reminder falls due before that.

        Who it goes to is recorded here, in the same transaction (:meth:`record_recipients` from
        ``draft.poll_recipient_ids()``), so from the moment it opens its recipients can answer an
        audience only poll and see it as theirs, even while a queued site send has not emailed
        them yet. Opening a poll already open keeps its first window and recipients, so a
        repeated Send changes nothing.

        Raises:
            ValueError: The poll has no questions.
        """
        if self.is_sent:
            return
        if not self.questions.exists():
            raise ValueError("Add at least one question.")
        self.opens_at = now
        self.closes_at = now + timedelta(days=self.run_days)
        self.remind_at = (
            None if self.remind_days_before is None else self.closes_at - timedelta(days=self.remind_days_before)
        )
        with transaction.atomic():
            self.save(update_fields=["opens_at", "closes_at", "remind_at"])
            self.record_recipients(self.draft.poll_recipient_ids())
            if self.draft.send_email:
                # An address can only take part by email, so with the email off none is sent the poll.
                self.record_addresses(self.draft.poll_recipient_emails())

    def record_recipients(self, user_ids: set[int]) -> None:
        """Note who this poll was sent to: the member of each account in ``user_ids``.

        An account with no member is left out. Recording someone twice changes nothing, so a
        retried send can record again.
        """
        from membership.models import Member

        member_pks = Member.objects.filter(user_id__in=list(user_ids)).values_list("pk", flat=True)
        EmailPollRecipient.objects.bulk_create(
            (EmailPollRecipient(poll=self, member_id=pk) for pk in member_pks), ignore_conflicts=True
        )

    def record_addresses(self, addresses: set[str]) -> None:
        """Note the guild mailing list addresses this poll was sent to (#1764 AC10), lower-cased.

        An address that a member recipient's account already uses is left out, so nobody gets the
        poll twice. Recording an address twice changes nothing.
        """
        reached = {
            address.strip().lower()
            for address in self.recipients.filter(member__user__isnull=False).values_list(
                "member__user__email", flat=True
            )
            if address
        }
        fresh = sorted({address.strip().lower() for address in addresses if address.strip()} - reached)
        EmailPollRecipient.objects.bulk_create(
            (EmailPollRecipient(poll=self, email=address) for address in fresh), ignore_conflicts=True
        )

    def is_recipient(self, member: Member) -> bool:
        """Whether this poll was sent to ``member``."""
        return self.recipients.filter(member=member).exists()

    def answer_refusal(self, member: Member, now: datetime) -> str:
        """Why ``member`` may not answer at ``now``, or ``""`` when they may.

        Closed (or never sent) polls refuse everyone; an audience only poll refuses anyone it was not sent to.
        """
        if not self.is_open(now):
            return POLL_CLOSED
        if self.audience_only and not self.is_recipient(member):
            return DIFFERENT_GROUP
        return ""

    def address_refusal(self, email: str, now: datetime) -> str:
        """Why the mailing list address ``email`` may not answer at ``now`` (#1764 AC10), or ``""``.

        Closed (or never sent) polls refuse it, and so does an address the poll was not sent to.
        """
        if not self.is_open(now):
            return POLL_CLOSED
        if not self.recipients.filter(member__isnull=True, email=email).exists():
            return DIFFERENT_GROUP
        return ""

    def make_address_token(self, email: str) -> str:
        """The token in a mailing list address's email link (#1764 AC10): it names the poll and the address, nothing else."""
        return signing.dumps({"poll": self.pk, "email": email}, salt=_ADDRESS_TOKEN_SALT)

    @staticmethod
    def read_address_token(token: str, now: datetime) -> tuple[EmailPoll, str]:
        """The poll and mailing list address an address's emailed link names, while the poll is open.

        It names an address and never an account, so it signs nobody in.

        Raises:
            BadPollLinkError: The token is tampered or unreadable (a member's token included, as it
                has its own salt), names an address the poll was not sent to, or its poll has closed.
        """
        try:
            data = signing.loads(token, salt=_ADDRESS_TOKEN_SALT)
        except signing.BadSignature as error:
            raise BadPollLinkError(BAD_LINK) from error
        recipient = (
            EmailPollRecipient.objects.select_related("poll__draft")
            .filter(poll_id=data["poll"], member__isnull=True, email=data["email"])
            .first()
        )
        if recipient is None:
            raise BadPollLinkError(BAD_LINK)
        if not recipient.poll.is_open(now):
            raise BadPollLinkError(POLL_CLOSED)
        return recipient.poll, recipient.email

    def make_answer_token(self, member: Member) -> str:
        """The personal token in ``member``'s email link: it names them and this poll."""
        return signing.dumps({"poll": self.pk, "member": member.pk}, salt=_ANSWER_TOKEN_SALT)

    @staticmethod
    def read_answer_token(token: str, now: datetime) -> tuple[EmailPoll, Member]:
        """The poll and member an emailed link names, while the poll is open.

        Raises:
            BadPollLinkError: The token is tampered or unreadable, names someone the poll was not
                sent to, or its poll has closed (the message says which, for the member).
        """
        try:
            data = signing.loads(token, salt=_ANSWER_TOKEN_SALT)
        except signing.BadSignature as error:
            raise BadPollLinkError(BAD_LINK) from error
        recipient = (
            EmailPollRecipient.objects.select_related("poll__draft", "member")
            .filter(poll_id=data["poll"], member_id=data["member"])
            .first()
        )
        if recipient is None:
            raise BadPollLinkError(BAD_LINK)
        if not recipient.poll.is_open(now):
            raise BadPollLinkError(POLL_CLOSED)
        # The filter names a member, so this row is never a mailing list address's (#1764).
        return recipient.poll, cast("Member", recipient.member)

    def answer(
        self,
        *,
        member: Member | None = None,
        email: str = "",
        answers: dict[int, Given],
        now: datetime,
        write_ins: dict[int, str] | None = None,
    ) -> EmailPollResponse:
        """Save ``member``'s answers, or a mailing list address's (``email``, #1764 AC10), replacing any
        given before: the one way an answer is written.

        ``answers`` maps a question's pk to the text written (open-ended) or the option picked: an
        option pk as an int or a string of digits (as a form posts it), or a list of them. Every
        pick question needs an answer (exactly one for Pick one); an open-ended one may be left
        out or blank, and a blank one stores nothing, but a submission must answer something.

        Raises:
            AnswerRefusedError: The member may not answer (:meth:`answer_refusal`), a pick question
                is unanswered, Pick one has more than one pick, a pick is not one of the question's
                options, an answer has the wrong shape, a written answer is too long, or nothing at
                all was answered (``NO_ANSWERS``).
        """
        if (member is None) == (not email):
            raise ValueError("Answer as a member or as an address, exactly one.")
        refusal = self.answer_refusal(member, now) if member is not None else self.address_refusal(email, now)
        if refusal:
            raise AnswerRefusedError(refusal)
        rows = [
            row
            for question in self.questions.prefetch_related("options")
            for row in _answer_rows(question, answers, write_ins or {})
        ]
        if not rows:
            # Only an all open-ended poll gets here; an empty response would count as answered.
            raise AnswerRefusedError(NO_ANSWERS)
        with transaction.atomic():
            response, created = EmailPollResponse.objects.get_or_create(poll=self, member=member, email=email)
            response = EmailPollResponse.objects.select_for_update().get(pk=response.pk)
            if not created:
                response.save(update_fields=["updated_at"])
            response.answers.all().delete()
            for row in rows:
                row.response = response
            EmailPollAnswer.objects.bulk_create(rows)
        return response

    def results_level(
        self, member: Member | None, *, is_sender: bool = False, answered: bool | None = None
    ) -> ResultsLevel:
        """How much of the results ``member`` sees (#1142 AC14).

        Full (names, written answers, write-in text, the Responses table) for a sender and an
        admin, and, while results are not public, for whoever answered. Totals (the bars only) for
        any other member while :attr:`public_results` is on. None otherwise. A sender is the draft's
        author, or anyone the caller found may open the poll's row on Email Members (``is_sender``:
        ``hub.views._announcement_rows``, which needs the request), such as a guild's co-lead.
        ``answered`` is whether they answered when the caller already knows (a list's annotation);
        ``None`` asks the database.
        """
        if member is None:
            return ResultsLevel.NONE
        if self.sees_addresses(member, is_sender=is_sender):
            return ResultsLevel.FULL
        if self.public_results:
            return ResultsLevel.TOTALS
        if answered is None:
            answered = self.responses.filter(member=member).exists()
        return ResultsLevel.FULL if answered else ResultsLevel.NONE

    def sees_addresses(self, member: Member, *, is_sender: bool = False) -> bool:
        """Whether ``member`` is a sender (``is_sender``, or the draft's author) or an admin (#1764).

        They see everything, a mailing list address by itself included; any other Full viewer reads
        :data:`MAILING_LIST_GUEST` in its place.
        """
        return (
            is_sender or member.is_fog_admin or (member.user_id is not None and member.user_id == self.draft.author_id)
        )

    def may_see_results(self, member: Member | None, *, is_sender: bool = False) -> bool:
        """Whether ``member`` sees any results at all (:meth:`results_level` is not None)."""
        return self.results_level(member, is_sender=is_sender) != ResultsLevel.NONE

    def results(self, *, full: bool = True, show_addresses: bool = False) -> EmailPollResults:
        """The results: everything in four queries, or with ``full`` off the pick totals alone, which never reads a name.

        A mailing list address shows by itself only with ``show_addresses`` (:meth:`sees_addresses`);
        otherwise it reads :data:`MAILING_LIST_GUEST`.
        """
        return EmailPollResults.load(self, full=full, show_addresses=show_addresses)

    def results_email_html(self) -> SafeString:
        """The results email's block under the sender's message (#1142 AC15): each pick question's bars.

        App-built from the counts at render time and never from the editable message, so it never
        passes the body sanitizer, as a funding snapshot's chart does. Totals only: no name, written
        answer or write-in text. Empty with no pick question.
        """
        from django.template.loader import render_to_string

        from core.events.templates import style_rich_email_fragment

        results = self.results(full=False)
        if not results.questions:
            return mark_safe("")
        heading = style_rich_email_fragment(f"<h3>{escape(self.results_heading)}</h3>")
        chart = render_to_string("polls/emails/_results_chart.html", {"results": results})
        return mark_safe(heading + chart)

    @property
    def results_heading(self) -> str:
        """The line over the results email's bars: how many answered."""
        count = self.responses.count()
        return f"Poll results: {count} {'person' if count == 1 else 'people'} answered"

    def results_text_lines(self) -> list[str]:
        """The same totals as plain lines for the results email's text part."""
        lines = [self.results_heading]
        for item in self.results(full=False).questions:
            lines.append(item.question.text)
            lines.extend(f"  {option.text}: {option.votes} ({option.percent}%)" for option in item.options)
        return lines

    def create_results_draft(self) -> AnnouncementDraft:
        """Make the results email draft (#1142 AC15): "Results: <title>", the poll's audience, linked here.

        Its body is blank for the sender to write; the bars come from :meth:`results_email_html` under
        it. A guild or class draft's checklist starts as exactly the people the poll was sent to,
        the guild's mailing list addresses among them (#1764 AC11); any other audience sends to them directly
        (``AnnouncementDraft.results_recipient_ids``). Nothing is sent.
        """
        from membership.models import AnnouncementDraft

        source = self.draft
        users = sorted(self.recipients.filter(member__user__isnull=False).values_list("member__user_id", flat=True))
        addresses = sorted(self.recipients.filter(member__isnull=True).values_list("email", flat=True))
        return AnnouncementDraft.objects.create(
            kind=AnnouncementDraft.Kind.EMAIL,
            author=source.author,
            title=f"Results: {source.title}"[:300],
            body="",
            audience=source.audience,
            guild=source.guild,
            class_offering=source.class_offering,
            recipient_selection={"users": users, "custom": addresses},
            include_waitlist=source.include_waitlist,
            results_of_poll=self,
        )

    def answers_of(self, member: Member | None, *, email: str = "") -> SavedAnswers:
        """``member``'s saved answers, or with ``member`` None the mailing list address ``email``'s: by
        question pk, the text written or the option pks picked, and the text typed for any write-in
        they picked. Empty if none. One query."""
        saved: dict[int, str | list[int]] = {}
        write_ins: dict[int, str] = {}
        given = EmailPollAnswer.objects.filter(response__poll=self, response__member=member, response__email=email)
        for answer in given.order_by("pk"):
            if answer.option_id is None:
                saved[answer.question_id] = answer.text
                continue
            picks = saved.setdefault(answer.question_id, [])
            assert isinstance(picks, list)  # one question is never both written and picked
            picks.append(answer.option_id)
            if answer.text:
                write_ins[answer.question_id] = answer.text
        return SavedAnswers(answers=saved, write_ins=write_ins)

    @property
    def answer_path(self) -> str:
        """The plain link: anyone signed in may open it (only recipients may answer an audience only poll)."""
        from django.urls import reverse

        return reverse("polls:email_poll", args=[self.pk])

    def address_link(self, email: str) -> str:
        """The mailing list address ``email``'s own link (#1764 AC10), absolute for an email: it answers as that address."""
        from django.urls import reverse

        from core.urls_util import member_absolute_url

        return member_absolute_url(reverse("polls:email_poll_address_link", args=[self.make_address_token(email)]))

    def answer_link(self, member: Member) -> str:
        """``member``'s personal link, absolute for an email: it answers as them without signing in."""
        from django.urls import reverse

        from core.urls_util import member_absolute_url

        return member_absolute_url(reverse("polls:email_poll_link", args=[self.make_answer_token(member)]))

    def deliver(self) -> int:
        """Email the go-live notice to everyone recorded at :meth:`open`, each with their personal link.

        Never works out the recipients again: it reads the ones :meth:`open` recorded, so the
        people emailed are exactly the people the poll admits. Sends nothing when the draft's
        Email when it goes live is off. Skips anyone who turned off the makerspace announcement
        email on Settings; the event's own Email switch applies inside ``emit`` as well. Every
        email shares the period ``email_poll:<pk>:live`` and the ledger keys on each person, so a
        retried send (the site queue) emails only those the first run did not reach. A mailing list
        address (#1764 AC10) gets its own email with its own address link, deduped on the ledger by
        address.

        Returns:
            How many people were emailed.

        Raises:
            ValueError: The poll has not been opened.
        """
        if not self.is_sent:
            raise ValueError("Open the poll before emailing it.")
        if not self.draft.send_email:
            return 0
        members = self._email_each(
            self.recipients.filter(member__isnull=False), EMAIL_POLL_LIVE, self.email_subject, "live"
        )
        # An address that unsubscribed since the poll opened (#1766) is not emailed.
        from membership.models import GuildMailingListOptOut

        left = (
            GuildMailingListOptOut.objects.addresses_for(cast("Guild", self.draft.guild)) if self.draft.guild else set()
        )
        addresses = self._email_addresses(
            self.recipients.filter(member__isnull=True).exclude(email__in=sorted(left)),
            EMAIL_POLL_LIVE,
            self.email_subject,
            "live",
        )
        return members + addresses

    def remind(self) -> int:
        """Email the one reminder to everyone recorded at :meth:`open` who has not answered (#1142 part 4).

        Sent whatever "Email when it goes live" says: the reminder is its own switch. Follows the
        announcement email switch like :meth:`deliver`, under the period
        ``email_poll:<pk>:reminder``, so a retried run reminds nobody twice. A mailing list address
        (#1764 AC10) is reminded only while it is still on the guild's mailing list and has not
        unsubscribed from it (#1766).

        Returns:
            How many people were emailed.
        """
        from membership.models import GuildMailingListEmail, GuildMailingListOptOut

        subject = f"Poll closing soon: {self.draft.title}"
        responses = EmailPollResponse.objects.filter(poll=self)
        # Only the member rows: a NULL in a NOT IN list would leave every member out.
        answered = responses.filter(member__isnull=False).values("member_id")
        waiting = self.recipients.filter(member__isnull=False).exclude(member_id__in=answered)
        listed = {
            address.strip().lower()
            for address in GuildMailingListEmail.objects.filter(guild=self.draft.guild, user__isnull=True).values_list(
                "email", flat=True
            )
        }
        # An address that unsubscribed keeps its list row (#1766), so it is taken out here.
        listed -= GuildMailingListOptOut.objects.addresses_for(cast("Guild", self.draft.guild))
        unanswered = self.recipients.filter(member__isnull=True, email__in=sorted(listed)).exclude(
            email__in=responses.filter(member__isnull=True).values("email")
        )
        return self._email_each(waiting, EMAIL_POLL_REMINDER, subject, "reminder") + self._email_addresses(
            unanswered, EMAIL_POLL_REMINDER, subject, "reminder"
        )

    def _email_each(self, recipients: models.QuerySet[EmailPollRecipient], event: str, subject: str, name: str) -> int:
        """Emit ``event`` once per recipient with an account, each with their own link, as ``polls/emails/email_poll_<name>``.

        One emit per person, because each email carries that member's token; every one shares the
        period ``email_poll:<pk>:<name>`` and the ledger keys on the person. Anyone who turned off
        the makerspace announcement email is skipped; the event's own Email switch applies in ``emit``.

        Returns:
            How many people were emailed.
        """
        from core.events.registry import Channel
        from core.events.senders import emit_with_email_shell

        rows = list(recipients.select_related("member__user").filter(member__user__isnull=False))
        # Every row here is a member's: the filter above drops the mailing list addresses (#1764).
        muted = _announcement_email_off({cast(int, cast("Member", row.member).user_id) for row in rows})
        question_count = self.questions.count()
        emailed = 0
        for row in rows:
            member = cast("Member", row.member)
            if member.user_id in muted:
                continue
            result = emit_with_email_shell(
                event,
                actor=self.draft.author,
                context={"user": member.user},
                subject=subject,
                text_template=f"polls/emails/email_poll_{name}.txt",
                html_template=f"polls/emails/email_poll_{name}.html",
                template_context=self._email_context(member, question_count),
                url=self.answer_path,
                period=f"email_poll:{self.pk}:{name}",
                recipient_user_ids={cast(int, member.user_id)},
                log_activity=False,
            )
            emailed += sum(1 for _user_pk, channel in result.delivered if channel is Channel.EMAIL)
        return emailed

    def _email_addresses(
        self, recipients: models.QuerySet[EmailPollRecipient], event: str, subject: str, name: str
    ) -> int:
        """Emit ``event`` once per mailing list address in ``recipients`` (#1764 AC10), each with its own address link.

        Email only, to that address and to no account (``recipient_user_ids`` empty), under the
        period ``email_poll:<pk>:<name>``; the ledger keys on the address, so a retried run emails
        nobody twice. It goes as a guild mailing list guest's email (#1766): its footer's unsubscribe
        line and ``List-Unsubscribe`` headers leave this guild's list, like the guild's announcements.

        Returns:
            How many addresses were emailed.
        """
        from core.email_prefs import GuildListLink
        from core.events.emit import emit
        from core.events.registry import Channel
        from core.events.senders import email_shell_message

        rows = list(recipients)
        if not rows:
            return 0
        guild = cast("Guild", self.draft.guild)
        link = GuildListLink(guild_pk=guild.pk, guild_name=guild.name)
        question_count = self.questions.count()
        emailed = 0
        for row in rows:
            message = email_shell_message(
                event_key=event,
                subject=subject,
                text_template=f"polls/emails/email_poll_{name}.txt",
                html_template=f"polls/emails/email_poll_{name}.html",
                template_context=self._address_email_context(row.email, question_count),
                url=self.answer_path,
            )
            result = emit(
                event,
                actor=self.draft.author,
                # No account: the single_user resolver resolves nobody, so the address is the only delivery.
                context={"user": None},
                url=self.answer_path,
                messages={Channel.EMAIL: message},
                extra_emails=[row.email],
                extra_emails_guild_list=link,
                period=f"email_poll:{self.pk}:{name}",
                recipient_user_ids=set(),
                log_activity=False,
            )
            emailed += sum(1 for _user_pk, channel in result.delivered if channel is Channel.EMAIL)
        return emailed

    def _address_email_context(self, email: str, question_count: int) -> dict[str, Any]:
        """What the poll emails read for a mailing list address: its own link, and no Polls page (it has no account)."""
        return {
            "first_name": "there",
            "title": self.draft.title,
            "intro": self.intro,
            "question_count": question_count,
            "closes_label": self.closes_label,
            "answer_url": self.address_link(email),
            "polls_url": "",
        }

    @property
    def email_subject(self) -> str:
        """The emails' subject: ``Poll: <title>``."""
        return f"Poll: {self.draft.title}"

    def _email_context(self, member: Member, question_count: int) -> dict[str, Any]:
        """What ``polls/emails/email_poll_live.{txt,html}`` read for ``member``."""
        from django.urls import reverse

        from core.urls_util import member_absolute_url

        return {
            "first_name": member.greeting_name.split(" ")[0],
            "title": self.draft.title,
            "intro": self.intro,
            "question_count": question_count,
            "closes_label": self.closes_label,
            "answer_url": self.answer_link(member),
            "polls_url": member_absolute_url(reverse("polls:mine")),
        }


def _announcement_email_off(user_ids: set[int]) -> set[int]:
    """The accounts among ``user_ids`` that turned the makerspace announcement email off, in one query."""
    from core.models import NotificationPreference

    return set(
        NotificationPreference.objects.filter(
            user_id__in=list(user_ids), event_key=_ANNOUNCEMENT_EVENT, channel="email", enabled=False
        ).values_list("user_id", flat=True)
    )


@dataclass(frozen=True)
class EmailPollPage:
    """One email poll as one member sees its page (#1142 part 2).

    ``outsider`` is a member an audience only poll was not sent to (and who is not its sender
    or an admin): they see "This poll was sent to a different group." and nothing more.
    ``results`` is set only for those :meth:`EmailPoll.results_level` allows, and holds the pick
    totals alone for a Totals viewer (#1142 AC14).
    """

    poll: EmailPoll
    is_open: bool
    outsider: bool
    can_answer: bool
    has_answered: bool
    results: EmailPollResults | None

    @classmethod
    def load(cls, poll: EmailPoll, member: Member, now: datetime, *, is_sender: bool = False) -> EmailPollPage:
        """The page for ``member`` at ``now``; ``is_sender`` as :meth:`EmailPoll.may_see_results` takes it."""
        level = poll.results_level(member, is_sender=is_sender)
        outsider = level == ResultsLevel.NONE and poll.audience_only and not poll.is_recipient(member)
        return cls(
            poll=poll,
            is_open=poll.is_open(now),
            outsider=outsider,
            can_answer=not outsider and poll.answer_refusal(member, now) == "",
            has_answered=poll.responses.filter(member=member).exists(),
            results=None
            if level == ResultsLevel.NONE
            else poll.results(
                full=level == ResultsLevel.FULL, show_addresses=poll.sees_addresses(member, is_sender=is_sender)
            ),
        )

    @classmethod
    def for_address(cls, poll: EmailPoll, email: str, now: datetime) -> EmailPollPage:
        """The page for the mailing list address ``email`` (#1764 AC10), reached only by its own link.

        It answers and updates until the poll closes. It sees the pick totals only while the poll's
        results are public, and never a member's name, written answer or the Responses table.
        """
        return cls(
            poll=poll,
            is_open=poll.is_open(now),
            outsider=False,
            can_answer=poll.address_refusal(email, now) == "",
            has_answered=poll.responses.filter(member__isnull=True, email=email).exists(),
            results=poll.results(full=False) if poll.public_results else None,
        )


class RowAction(models.TextChoices):
    """The one button an email poll's row offers a member (#1764 AC3)."""

    ANSWER = "answer", "Answer"
    RESULTS = "results", "View Results"
    NONE = "none", "Nothing"


@dataclass(frozen=True)
class EmailPollRow:
    """One email poll in a list (a guild's Polls tab, Home's Poll block, Past Polls) as one member sees it (#1764).

    ``poll`` carries the :meth:`EmailPollQuerySet.with_viewer` annotations, so a list costs one query.
    ``shows_counts`` is "N of M answered", for whoever may send the poll; ``poll`` then also
    carries :meth:`EmailPollQuerySet.with_counts`.
    """

    poll: EmailPoll
    is_open: bool
    action: RowAction
    shows_counts: bool = False

    @classmethod
    def for_poll(
        cls, poll: EmailPoll, member: Member | None, now: datetime, *, is_sender: bool = False
    ) -> EmailPollRow:
        """``poll``'s row for ``member``: Answer while they may and have not, else View Results when they may see them."""
        is_open = poll.is_open(now)
        answered = bool(poll.answered)  # type: ignore[attr-defined]  # with_viewer annotation
        received = bool(poll.received)  # type: ignore[attr-defined]  # with_viewer annotation
        if member is not None and is_open and not answered and (received or not poll.audience_only):
            action = RowAction.ANSWER
        elif poll.results_level(member, is_sender=is_sender, answered=answered) != ResultsLevel.NONE:
            action = RowAction.RESULTS
        else:
            action = RowAction.NONE
        return cls(poll=poll, is_open=is_open, action=action, shows_counts=is_sender)

    @classmethod
    def home_for(cls, member: Member, now: datetime) -> EmailPollRow | None:
        """Home's Poll block: the open poll to Everyone closing soonest, or None (one query)."""
        poll = EmailPoll.objects.site_wide().open_at(now).with_viewer(member).order_by("closes_at", "pk").first()
        return None if poll is None else cls.for_poll(poll, member, now)


@dataclass(frozen=True)
class PastPoll:
    """One entry on Past Polls (#1764 AC4): an old poll's card or an email poll's row, never both."""

    card: PollCard | None = None
    row: EmailPollRow | None = None


def past_polls_page(
    member: Member, now: datetime, number: str | None, per_page: int, *, guilds: models.QuerySet[Guild]
) -> tuple[Page[Any], list[PastPoll]]:
    """Page ``number`` of Past Polls: closed old polls and closed polls to Everyone or a guild, latest close first.

    A guild's poll of either kind shows only when its guild is in ``guilds``, the guilds the viewer
    may see (``membership.permissions.sidebar_guilds``: active ones, plus a hidden one for its lead,
    staff and admins), read as a subquery; site wide polls always show. One union query orders and
    counts both kinds by ``closes_at``; then the page's own rows load, so a page costs the same
    however many polls there are.

    Returns:
        The page (for the pager) and its entries in order.
    """
    from django.core.paginator import Paginator

    seen = guilds.order_by().values("pk")
    kinds = (
        Poll.objects.closed_at(now)
        .filter(Q(guild__isnull=True) | Q(guild__in=seen))
        .order_by()
        .annotate(kind=Value("poll"))
        .values_list("kind", "pk", "closes_at")
        .union(
            EmailPoll.objects.on_past_polls(now)
            .filter(Q(draft__guild__isnull=True) | Q(draft__guild__in=seen))
            .order_by()
            .annotate(kind=Value("email"))
            .values_list("kind", "pk", "closes_at")
        )
        .order_by("-closes_at", "-pk")
    )
    page = Paginator(kinds, per_page).get_page(number)
    keys = [(kind, pk) for kind, pk, _closes in page.object_list]
    old = {
        poll.pk: poll
        for poll in Poll.objects.filter(pk__in=[pk for kind, pk in keys if kind == "poll"]).select_related("guild")
    }
    cards = {card.poll.pk: card for card in PollCard.for_polls(list(old.values()), member, now)} if old else {}
    emailed = EmailPoll.objects.filter(pk__in=[pk for kind, pk in keys if kind == "email"])
    rows = {
        poll.pk: EmailPollRow.for_poll(poll, member, now)
        for poll in emailed.with_viewer(member).select_related("draft__guild")
    }
    return page, [PastPoll(card=cards[pk]) if kind == "poll" else PastPoll(row=rows[pk]) for kind, pk in keys]


def _option_rows(spec: QuestionSpec) -> list[tuple[str, bool]]:
    """A question's options to store, in order: ``(text, is_write_in)``, the write-in last."""
    rows = [(text, False) for text in spec.filled_options]
    return [*rows, (spec.write_in_label, True)] if spec.write_in_label else rows


def _answer_rows(
    question: EmailPollQuestion, answers: dict[int, Given], write_ins: dict[int, str]
) -> list[EmailPollAnswer]:
    """The answer rows ``answers`` gives ``question`` (unsaved, no response yet).

    A picked write-in option (#1142 AC13) carries the text the member typed for it, from
    ``write_ins``; text for a write-in nobody picked is dropped.

    Raises:
        AnswerRefusedError: See :meth:`EmailPoll.answer`.
    """
    given = answers.get(question.pk)  # A question left out is unanswered, which only an open one may be.
    if question.kind == QuestionKind.OPEN:
        if given is not None and not isinstance(given, str):
            raise AnswerRefusedError(f"Write your answer to: {question.text}")
        text = (given or "").strip()
        if len(text) > OPEN_ANSWER_MAX_LENGTH:
            raise AnswerRefusedError(f"Keep each written answer to {OPEN_ANSWER_MAX_LENGTH} characters or fewer.")
        return [EmailPollAnswer(question=question, text=text)] if text else []
    picked = _picked_pks(question, given)
    if not picked:
        raise AnswerRefusedError(f"Answer this question: {question.text}")
    if question.kind == QuestionKind.PICK_ONE and len(picked) > 1:
        raise AnswerRefusedError(f"Pick one answer for: {question.text}")
    offered = {option.pk: option for option in question.options.all()}
    if any(pk not in offered for pk in picked):
        raise AnswerRefusedError("That choice is not part of this poll.")
    return [
        EmailPollAnswer(question=question, option_id=pk, text=_write_in_text(offered[pk], question, write_ins))
        for pk in picked
    ]


def _write_in_text(option: EmailPollOption, question: EmailPollQuestion, write_ins: dict[int, str]) -> str:
    """What the member typed for a picked write-in option; blank for any other option.

    Raises:
        AnswerRefusedError: A picked write-in with no text, or text over ``ANSWER_MAX_LENGTH``.
    """
    if not option.is_write_in:
        return ""
    text = (write_ins.get(question.pk) or "").strip()  # Missing text is refused just below.
    if not text:
        raise AnswerRefusedError(f"Write your answer for {option.text}.")
    if len(text) > ANSWER_MAX_LENGTH:
        raise AnswerRefusedError(f"Keep your answer for {option.text} to {ANSWER_MAX_LENGTH} characters or fewer.")
    return text


def _picked_pks(question: EmailPollQuestion, given: Given | None) -> list[int]:
    """The option pks ``given`` names for a pick question, once each, in order.

    Takes an int, a string of digits, or a list or tuple of either; nothing given is no pick.

    Raises:
        AnswerRefusedError: Anything else (a word, a bool, a nested list), so a bad post is a
            message for the member and never a 500.
    """
    if given is None:
        return []
    items = list(given) if isinstance(given, list | tuple) else [given]
    picked: list[int] = []
    for item in items:
        if isinstance(item, int) and not isinstance(item, bool):
            picked.append(item)
        elif isinstance(item, str) and item.strip().isascii() and item.strip().isdigit():
            picked.append(int(item.strip()))
        else:
            raise AnswerRefusedError(f"Pick from the choices for: {question.text}")
    return list(dict.fromkeys(picked))


class EmailPollQuestion(models.Model):
    """One question of an email poll, in the order the sender wrote them."""

    poll = models.ForeignKey(
        EmailPoll, on_delete=models.CASCADE, related_name="questions", help_text="The poll this question is in."
    )
    position = models.PositiveSmallIntegerField(help_text="Its place in the poll, from 0.")
    text = models.CharField(max_length=QUESTION_MAX_LENGTH, help_text="The question as members read it.")
    kind = models.CharField(max_length=4, choices=QuestionKind.choices, help_text="What kind of answer it takes.")

    class Meta:
        ordering = ["poll", "position"]
        constraints = [models.UniqueConstraint(fields=["poll", "position"], name="emailpollq_one_per_position")]

    def __str__(self) -> str:
        return self.text


class EmailPollOption(models.Model):
    """One choice of a Pick one or Pick any question, in the order the sender wrote them."""

    question = models.ForeignKey(
        EmailPollQuestion, on_delete=models.CASCADE, related_name="options", help_text="The question it answers."
    )
    position = models.PositiveSmallIntegerField(help_text="Its place in the list, from 0.")
    text = models.CharField(max_length=ANSWER_MAX_LENGTH, help_text="The choice as members read it.")
    is_write_in = models.BooleanField(
        default=False,
        db_default=False,
        help_text="The question's write-in (#1142): picking it asks the member to type their own answer. Always last.",
    )

    class Meta:
        ordering = ["question", "position"]
        constraints = [
            models.UniqueConstraint(fields=["question", "position"], name="emailpollopt_one_per_position"),
            models.UniqueConstraint(
                fields=["question"], condition=Q(is_write_in=True), name="emailpollopt_one_write_in"
            ),
        ]

    def __str__(self) -> str:
        return self.text


class EmailPollRecipient(models.Model):
    """One member, or one guild mailing list address (#1764), an email poll was sent to, recorded at send."""

    poll = models.ForeignKey(EmailPoll, on_delete=models.CASCADE, related_name="recipients", help_text="The poll sent.")
    member = models.ForeignKey(
        "membership.Member",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="email_poll_receipts",
        help_text="Who it was sent to. Blank for a mailing list address, which is in email instead.",
    )
    email = models.EmailField(
        max_length=254,
        blank=True,
        default="",
        db_default="",
        help_text="The guild mailing list address it was sent to, lower-cased (#1764). Blank for a member.",
    )
    sent_at = models.DateTimeField(auto_now_add=True, help_text="When it was recorded as sent to them.")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["poll", "member"], condition=Q(member__isnull=False), name="emailpollrcpt_member_once"
            ),
            models.UniqueConstraint(fields=["poll", "email"], condition=~Q(email=""), name="emailpollrcpt_email_once"),
            models.CheckConstraint(
                condition=(Q(member__isnull=False) & Q(email="")) | (Q(member__isnull=True) & ~Q(email="")),
                name="emailpollrcpt_member_xor_email",
            ),
        ]

    def __str__(self) -> str:
        return f"Poll {self.poll_id} sent to {f'member {self.member_id}' if self.member_id else self.email}"


class EmailPollResponse(models.Model):
    """One member's, or one mailing list address's (#1764), answers to one email poll; Update Answers rewrites them in place."""

    poll = models.ForeignKey(
        EmailPoll, on_delete=models.CASCADE, related_name="responses", help_text="The poll answered."
    )
    member = models.ForeignKey(
        "membership.Member",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="email_poll_responses",
        help_text="Who answered. Blank for a mailing list address, which is in email instead.",
    )
    email = models.EmailField(
        max_length=254,
        blank=True,
        default="",
        db_default="",
        help_text="The mailing list address that answered, lower-cased (#1764). Blank for a member.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When they first answered.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When they last sent or updated their answers.")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["poll", "member"], condition=Q(member__isnull=False), name="emailpollresp_member_once"
            ),
            models.UniqueConstraint(fields=["poll", "email"], condition=~Q(email=""), name="emailpollresp_email_once"),
            models.CheckConstraint(
                condition=(Q(member__isnull=False) & Q(email="")) | (Q(member__isnull=True) & ~Q(email="")),
                name="emailpollresp_member_xor_email",
            ),
        ]

    @property
    def name(self) -> str:
        """Who answered: the member's name, or the mailing list address (#1764 AC11)."""
        return self.member.display_name if self.member is not None else self.email

    def shown_name(self, show_addresses: bool) -> str:
        """Who answered as one results viewer reads it: a mailing list address only for a sender or an admin
        (``show_addresses``), else :data:`MAILING_LIST_GUEST`; a member's name always."""
        return self.name if self.member is not None or show_addresses else MAILING_LIST_GUEST

    def __str__(self) -> str:
        who = f"Member {self.member_id}" if self.member_id else self.email
        return f"{who} answered poll {self.poll_id}"


class EmailPollAnswer(models.Model):
    """One answer within a response: a picked option (a Pick any question may have several) or written text."""

    response = models.ForeignKey(
        EmailPollResponse, on_delete=models.CASCADE, related_name="answers", help_text="The response it is part of."
    )
    question = models.ForeignKey(
        EmailPollQuestion, on_delete=models.CASCADE, related_name="answers", help_text="The question it answers."
    )
    option = models.ForeignKey(
        EmailPollOption,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="answers",
        help_text="The option picked. Blank for a written answer.",
    )
    text = models.TextField(
        max_length=OPEN_ANSWER_MAX_LENGTH,
        blank=True,
        default="",
        help_text="The written answer to an open-ended question, or what was typed for a picked write-in option.",
    )

    class Meta:
        constraints = [
            # An open-ended answer has text; an option answer may carry text only for a write-in,
            # which EmailPoll.answer holds (a constraint cannot read the option's is_write_in).
            models.CheckConstraint(
                condition=Q(option__isnull=False) | ~Q(text=""),
                name="emailpollans_open_has_text",
            ),
            models.UniqueConstraint(
                fields=["response", "option"], condition=Q(option__isnull=False), name="emailpollans_one_per_option"
            ),
            models.UniqueConstraint(
                fields=["response", "question"], condition=Q(option__isnull=True), name="emailpollans_one_text"
            ),
        ]

    def __str__(self) -> str:
        return f"Answer to question {self.question_id}"


def _cell_text(answer: EmailPollAnswer, option_text: dict[int, str]) -> str:
    """One answer as a Responses table cell: the text written, the option, or ``Option: what they typed``."""
    if answer.option_id is None:
        return answer.text
    label = option_text[answer.option_id]
    return f"{label}: {answer.text}" if answer.text else label


@dataclass(frozen=True)
class SavedAnswers:
    """A member's saved response as the answer form fills it in: picks or text, and write-in text."""

    answers: dict[int, str | list[int]]
    write_ins: dict[int, str]


@dataclass(frozen=True)
class OptionResult:
    """One option's count and its share of everyone who answered, rounded.

    ``pk`` is the option's, so the shared tally partial (``_poll_results.html``) can compare it
    with ``my_choice_pk`` and never mark every row as the viewer's.
    """

    pk: int
    text: str
    votes: int
    percent: int
    is_write_in: bool = False
    written: tuple[WrittenReply, ...] = ()


@dataclass(frozen=True)
class WrittenReply:
    """One written answer with the name of the member who wrote it."""

    name: str
    text: str


@dataclass(frozen=True)
class QuestionResult:
    """One question's results: option bars for a pick question, written answers for an open one."""

    question: EmailPollQuestion
    options: tuple[OptionResult, ...]
    written: tuple[WrittenReply, ...]


@dataclass(frozen=True)
class ResponseRow:
    """One person's row of the Responses table: their name, then one cell per question in order."""

    name: str
    cells: tuple[str, ...]


@dataclass(frozen=True)
class EmailPollResults:
    """An email poll's results (#1142): each question's tally or written answers, and one row per person."""

    questions: tuple[QuestionResult, ...]
    rows: tuple[ResponseRow, ...]
    response_count: int
    full: bool = True

    @classmethod
    def load(cls, poll: EmailPoll, *, full: bool = True, show_addresses: bool = False) -> EmailPollResults:
        """Build the results in four queries: questions, options, responses, answers.

        A percent is the share of everyone who answered the poll, so Pick any shares can add past 100.
        With ``full`` off (#1142 AC14) it is :meth:`totals`: no name, written answer or row is read.
        A mailing list address's answer (#1764) names its address only with ``show_addresses`` (a
        sender or an admin); otherwise :data:`MAILING_LIST_GUEST`.
        """
        if not full:
            return cls.totals(poll)
        questions = list(poll.questions.prefetch_related("options"))
        responses = list(poll.responses.select_related("member").order_by("created_at", "pk"))
        option_text = {option.pk: option.text for question in questions for option in question.options.all()}
        given: dict[tuple[int, int], list[EmailPollAnswer]] = defaultdict(list)
        for answer in EmailPollAnswer.objects.filter(response__poll=poll).order_by("pk"):
            given[(answer.response_id, answer.question_id)].append(answer)
        votes = Counter(
            answer.option_id for answers in given.values() for answer in answers if answer.option_id is not None
        )
        total = len(responses)
        results = tuple(
            QuestionResult(
                question=question,
                options=tuple(
                    OptionResult(
                        pk=option.pk,
                        text=option.text,
                        votes=votes[option.pk],
                        percent=round(100 * votes[option.pk] / total) if total else 0,
                        is_write_in=option.is_write_in,
                        written=tuple(
                            WrittenReply(name=response.shown_name(show_addresses), text=answer.text)
                            for response in responses
                            for answer in given[(response.pk, question.pk)]
                            if answer.option_id == option.pk and answer.text
                        ),
                    )
                    for option in question.options.all()
                ),
                written=tuple(
                    WrittenReply(name=response.shown_name(show_addresses), text=answer.text)
                    for response in responses
                    for answer in given[(response.pk, question.pk)]
                    if answer.option_id is None
                ),
            )
            for question in questions
        )
        rows = tuple(
            ResponseRow(
                name=response.shown_name(show_addresses),
                cells=tuple(
                    ", ".join(_cell_text(answer, option_text) for answer in given[(response.pk, question.pk)])
                    for question in questions
                ),
            )
            for response in responses
        )
        return cls(questions=results, rows=rows, response_count=total)

    @classmethod
    def totals(cls, poll: EmailPoll) -> EmailPollResults:
        """The pick questions' counts and percents alone, in four queries that never read a member or any text."""
        questions = list(poll.questions.exclude(kind=QuestionKind.OPEN).prefetch_related("options"))
        total = poll.responses.count()
        votes = dict(
            EmailPollAnswer.objects.filter(response__poll=poll, option__isnull=False)
            .values_list("option_id")
            .annotate(n=Count("pk"))
            .values_list("option_id", "n")
        )
        results = tuple(
            QuestionResult(
                question=question,
                options=tuple(
                    OptionResult(
                        pk=option.pk,
                        text=option.text,
                        votes=votes.get(option.pk, 0),  # An option nobody picked has no row in the count.
                        percent=round(100 * votes.get(option.pk, 0) / total) if total else 0,
                        is_write_in=option.is_write_in,
                    )
                    for option in question.options.all()
                ),
                written=(),
            )
            for question in questions
        )
        return cls(questions=results, rows=(), response_count=total, full=False)


@dataclass(frozen=True)
class ReminderRun:
    """One run of ``send_email_poll_reminders``: polls reminded, people emailed, polls that failed."""

    polls: int
    emailed: int
    failed: int


def send_due_poll_reminders(now: datetime) -> ReminderRun:
    """Send every poll's reminder whose time has come, once each: the 15 minute job (#1142 part 4).

    Each due poll is claimed with a conditional update on ``reminder_sent_at``, so two runs at
    once remind it once. A poll whose emails fail gives its claim back for the next run; the
    ledger period ``email_poll:<pk>:reminder`` keeps anyone already reminded from a second one.
    One poll failing never stops the rest.
    """
    polls = emailed = failed = 0
    for pk in list(EmailPoll.objects.reminders_due(now).values_list("pk", flat=True)):
        if not EmailPoll.objects.filter(pk=pk, reminder_sent_at__isnull=True).update(reminder_sent_at=now):
            continue
        poll = EmailPoll.objects.select_related("draft__author").get(pk=pk)
        try:
            emailed += poll.remind()
        except Exception:
            logger.exception("Email poll %s: the reminder failed; the next run tries again.", pk)
            EmailPoll.objects.filter(pk=pk).update(reminder_sent_at=None)
            failed += 1
            continue
        polls += 1
    return ReminderRun(polls=polls, emailed=emailed, failed=failed)


@dataclass(frozen=True)
class ResultsDraftRun:
    """One run of ``draft_email_poll_results``: drafts made, polls with no pick question, and polls that failed."""

    drafted: int
    failed: int
    skipped: int = 0


def draft_due_poll_results(now: datetime) -> ResultsDraftRun:
    """Make each closed poll's results email draft, once: the 15 minute job (#1142 AC15).

    Each poll is claimed with a conditional update on ``results_drafted_at``, and the draft links
    back to it under a unique constraint, so two runs make one draft. A poll with no pick question
    has no totals to send: it is marked handled and gets no draft. A poll whose draft fails
    gives its claim back for the next run; one failing never stops the rest.
    """
    drafted = failed = skipped = 0
    for pk in list(EmailPoll.objects.results_due(now).values_list("pk", flat=True)):
        if not EmailPoll.objects.filter(pk=pk, results_drafted_at__isnull=True).update(results_drafted_at=now):
            continue
        if not EmailPollQuestion.objects.filter(poll_id=pk).exclude(kind=QuestionKind.OPEN).exists():
            # Only open-ended questions: no totals to send, so no draft. The claim stays, so it is handled.
            skipped += 1
            continue
        try:
            with transaction.atomic():
                EmailPoll.objects.select_related("draft").get(pk=pk).create_results_draft()
        except Exception:
            logger.exception("Email poll %s: its results draft failed; the next run tries again.", pk)
            EmailPoll.objects.filter(pk=pk).update(results_drafted_at=None)
            failed += 1
            continue
        drafted += 1
    return ResultsDraftRun(drafted=drafted, failed=failed, skipped=skipped)
