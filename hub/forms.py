"""Forms for the member hub."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from datetime import date as date_type
from decimal import Decimal, InvalidOperation
from functools import cached_property
import json
import logging
import re
from dataclasses import dataclass, replace
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Self, cast
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from django import forms
from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS
from django.core.validators import MaxLengthValidator
from django.db.models import Case, Q, QuerySet, TextChoices, Value, When
from django.urls import reverse
from django.utils import timezone
from django.utils.dates import MONTHS
from django.utils.formats import date_format
from django.utils.html import escape
from django.utils.text import slugify

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.core.files.uploadedfile import UploadedFile
    from django.http import QueryDict

    from classes.models import ClassOffering
    from core.models import HeroCropMixin as HeroCropModel
    from membership.models import AnnouncementDraft, GuildStaffMembership, OrientationMarking

from core.html_sanitize import clean_rich_body, clean_rich_html, limit_rich_text
from polls.models import (
    ANSWER_MAX_LENGTH,
    INTRO_MAX_LENGTH,
    MAX_OPTIONS,
    MAX_QUESTIONS,
    MIN_OPTIONS,
    QUESTION_MAX_LENGTH,
    EmailPoll,
    PollDraft,
    QuestionKind,
    QuestionSpec,
    ReminderLead,
    RunLength,
    closes_label,
)
from core.validators import (
    validate_image_pixels,
    validate_image_size,
    validate_wiki_upload,
)
from core.features import DEFAULT_SOON_MESSAGE
from core.forms import ReportPeriodForm
from core.monthly_update import (
    BIG_THREE,
    MAX_LINE_CHARS,
    PREVIEW_ROLES,
    Kind,
    Line,
    MonthlyUpdate,
    Placement,
    default_subject,
    draft_lines,
    feedback_text,
    month_label,
    roundtable_url,
)
from core.events.scheduling import next_tick
from core.models import (
    CalendarFeed,
    FeatureSwitch,
    FeedbackRequest,
    ScheduledJobState,
    SiteConfiguration,
    split_discord_ids,
)
from core.widgets import PageContentEditorWidget, RichBodyEditorWidget, RichTextEditorWidget
from membership.forms import (
    member_picker_key,
    member_picker_labels,
    member_picker_lookup,
    setup_location_field,
    tidy_name,
)
from membership.discord_removal import removals_are_on
from membership.financials import LOCKED_MESSAGE
from membership.markdown import sanitize_page_submission, sanitize_wiki_submission
from membership.names import member_label, user_display_name, user_label, user_name_or_email, without_email
from membership.orientation_pricing import DiscountKind, FirstDiscountScope, OrientationPrice, PriceKind, PriceTerms
from membership.permission_setup import spec_for
from membership.services.room_clashes import ROOM_FREE, ROOM_HORIZON, RoomCheck
from membership.space_open import SpaceUse
from membership.repeats import (
    BUILDER_ORDINALS,
    FREQUENCY_UNITS,
    WEEKDAY_NAMES,
    Builder,
    Pick,
    Preview,
    RepeatRule,
    first_fitting_start,
    pick_for_rule,
    preview,
    quick_picks,
    rule_for_pick,
    sentence_for,
)
from membership.models import (
    CouncilReminder,
    ANNOUNCEMENT_IMAGE_EXTENSIONS,
    STAFF_ORDER_STALE,
    ANNOUNCEMENT_IMAGE_INVALID,
    AdminCapability,
    CommunityEvent,
    DiscordGuildEmoji,
    Equipment,
    EquipmentReservation,
    EquipmentError,
    EquipmentHours,
    EventRSVP,
    Floorplan,
    Guild,
    GuildAnnouncement,
    GuildFAQItem,
    GuildLink,
    GuildMailingListEmail,
    GuildMeetingNote,
    GuildMeetingNoteAttachment,
    GuildOrientationSettings,
    HelpCategory,
    LeadershipBadge,
    LeadershipListing,
    LeadershipPage,
    LeadershipRole,
    LeadershipTab,
    Location,
    MapHotspot,
    Member,
    MemberContact,
    MemberSkill,
    OrgFAQItem,
    OrgInfoPage,
    OrgLink,
    OrientationAvailability,
    OrientationAvailabilityBlock,
    OrientationBooking,
    OrientationError,
    OrientationRecord,
    OrientationSlot,
    OrientationType,
    SetupPermission,
    Skill,
    SkillCategory,
    Space,
    SpaceRequest,
    SuspendedPersonError,
    SlideshowSlide,
    SlideshowZone,
    MAX_RSVP_PARTY_SIZE,
    RESERVED_WIKI_SLUGS,
    VotingSettings,
    WikiArticle,
    WikiAttachment,
    WikiPage,
    WikiPageFact,
    money_display,
    WikiWantedPage,
    duration_label,
    normalize_wiki_ask,
    orientation_way_phrase,
    reencode_announcement_image,
)

logger = logging.getLogger(__name__)


def _meeting_time_label(hour24: int, minute: int) -> str:
    """Render a 24h time as a friendly 12h label, e.g. (18, 0) -> '6:00 PM'."""
    hour12 = hour24 % 12 or 12
    suffix = "AM" if hour24 < 12 else "PM"
    return f"{hour12}:{minute:02d} {suffix}"


def half_hour_time_choices(required: bool) -> list[tuple[str, str]]:
    """Half-hour time-of-day slots, 6:00 AM–9:30 PM, as ("HH:MM", "6:00 AM") pairs.

    The one blessed source for every time-of-day picker (Rule 19: plain half-hour
    ``<select>``, never a per-minute ``type="time"`` input). A leading blank option is
    included only for optional fields.
    """
    slots = [
        (f"{hour:02d}:{minute:02d}", _meeting_time_label(hour, minute)) for hour in range(6, 22) for minute in (0, 30)
    ]
    return slots if required else [("", "—"), *slots]


def _parse_time_choice(value: str) -> time:
    """Parse an "HH:MM" half-hour choice into a ``datetime.time``."""
    hour_str, minute_str = value.split(":")
    return time(int(hour_str), int(minute_str))


def _seed_time_choice(form: forms.BaseForm, name: str, value: time) -> None:
    """Select ``value`` in a half-hour ``<select>``, preserving an off-grid legacy time.

    Real data may hold a :15 time from before the half-hour dropdowns; append it as its
    own option and seed it as the field/form initial so it round-trips untouched until the
    user picks a new time. Writing the form-level initial too makes it win over a
    ModelForm's instance-derived value.
    """
    field = cast(forms.ChoiceField, form.fields[name])
    key = value.strftime("%H:%M")
    choices = cast("list[tuple[str, str]]", field.choices)
    if key not in {choice_value for choice_value, _ in choices}:
        field.choices = [*choices, (key, _meeting_time_label(value.hour, value.minute))]
    field.initial = key
    form.initial[name] = key


# Preset meeting times on the half hour, 6:00 AM through 9:30 PM — one easy dropdown.
_MEETING_TIME_CHOICES: list[tuple[str, str]] = half_hour_time_choices(required=False)


class _FeaturedClassChoiceField(forms.ModelChoiceField):
    """Featured class picker options labeled with the next session date.

    Past runs keep PUBLISHED forever and duplicate_as_new_run reuses the title
    verbatim, so two runs of the same class are indistinguishable without a date.
    """

    def label_from_instance(self, obj: Any) -> str:
        upcoming = obj.first_upcoming_session_at
        if upcoming is None:
            return str(obj.title)
        return f"{obj.title} ({timezone.localtime(upcoming).strftime('%b %-d, %Y')})"


class GuildEditForm(forms.ModelForm):
    """Edit form for a guild's public-facing fields, including calendar integration."""

    _WEEKDAY_CHOICES = [("", "—")] + [
        (str(i), name)
        for i, name in enumerate(["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"])
    ]
    _WEEK_CHOICES = [("", "—"), ("1", "1st"), ("2", "2nd"), ("3", "3rd"), ("4", "4th"), ("5", "Last")]
    meeting_cadence = forms.ChoiceField(choices=Guild.MeetingCadence.choices, required=False, label="Meeting cadence")
    meeting_weekday = forms.TypedChoiceField(
        choices=_WEEKDAY_CHOICES, coerce=int, required=False, empty_value=None, label="Meeting day"
    )
    meeting_week_of_month = forms.TypedChoiceField(
        choices=_WEEK_CHOICES, coerce=int, required=False, empty_value=None, label="Week of month"
    )
    meeting_time_choice = forms.ChoiceField(choices=_MEETING_TIME_CHOICES, required=False, label="Meeting time")

    class Meta:
        model = Guild
        fields = [
            "name",
            "about",
            "wishlist",
            "donate_url",
            "essential_rules",
            "banner_image",
            "calendar_url",
            "calendar_color",
            "youtube_url",
            "meeting_cadence",
            "meeting_weekday",
            "meeting_week_of_month",
            "meeting_location",
            "meeting_next_override",
            "meeting_is_tba",
            "meeting_schedule",
            "contact_email",
            "discord_url",
            "discord_webhook_url",
            "discord_post_enabled",
            "website_url",
            "show_members",
            "show_location_status",
            "makes_class_posts",
            "featured_class",
            "faq_label",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Guild name"}),
            "discord_webhook_url": forms.URLInput(attrs={"placeholder": "https://discord.com/api/webhooks/..."}),
            "about": forms.Textarea(
                attrs={"rows": 5, "placeholder": "Tell members what this guild is about..."},
            ),
            "wishlist": forms.Textarea(
                attrs={
                    "rows": 5,
                    "placeholder": "e.g. A pug mill, kiln shelves, underglazes. What would help this guild most?",
                },
            ),
            "donate_url": forms.URLInput(attrs={"placeholder": "https://..."}),
            "essential_rules": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "e.g. Closed-toe shoes in the shop. No solo use of the kiln. Sign in at the front desk.",
                },
            ),
            "calendar_url": forms.URLInput(attrs={"placeholder": "https://calendar.google.com/calendar/ical/..."}),
            "calendar_color": forms.TextInput(
                attrs={"type": "color", "class": "pl-color-input"},
            ),
            "youtube_url": forms.URLInput(attrs={"placeholder": "https://youtube.com/watch?v=..."}),
            "meeting_location": forms.TextInput(attrs={"placeholder": "Studio B"}),
            "meeting_next_override": forms.DateInput(attrs={"type": "date"}),
            "meeting_schedule": forms.Textarea(
                attrs={"rows": 2, "placeholder": "Extra notes, e.g. 'bring your current project'"}
            ),
            "contact_email": forms.EmailInput(attrs={"placeholder": "guild@example.com"}),
        }
        labels = {
            "about": "About",
            "wishlist": "Wishlist",
            "donate_url": "Donate link (optional)",
            "essential_rules": "Essential / safety rules (for the flyer)",
            "banner_image": "Banner image",
            "calendar_url": "Google Calendar iCal URL",
            "calendar_color": "Calendar Color",
            "youtube_url": "YouTube video",
            "meeting_cadence": "Meeting cadence",
            "meeting_location": "Meeting location",
            "meeting_next_override": "Override next date (optional)",
            "meeting_is_tba": "No meeting scheduled yet (show TBA)",
            "meeting_schedule": "Meeting notes",
            "contact_email": "Contact email",
            "discord_url": "Discord channel link (shown to members)",
            "discord_webhook_url": "Email Members webhook (posts here, keep it private)",
            "discord_post_enabled": "Also post to our Discord",
            "website_url": "Website URL",
            "show_members": "Show members roster",
            "show_location_status": "Show location lights on the guild page",
            "makes_class_posts": "Make Instagram posts for this guild's classes",
            "featured_class": "Featured class",
            "faq_label": "FAQ / info section heading",
        }
        help_texts = {
            "donate_url": (
                "A Stripe payment link (buy.stripe.com or donate.stripe.com). In Stripe, create a Payment Link, "
                'choose "customer chooses amount", and paste the link here. Shown as a Donate button on your guild page.'
            ),
            "essential_rules": "Shown on your printable flyer. Keep it to a few short lines.",
            "banner_image": "Shown at the top of the guild page. Max 5 MB.",
            "faq_label": "The heading shown above this guild's FAQ / info section — e.g. 'Ceramics Info'. Defaults to 'FAQ'.",
            "calendar_url": (
                "In Google Calendar → Settings → your calendar → 'Secret address in iCal format'. "
                "Leave blank if you don't use Google Calendar."
            ),
            "calendar_color": "Color used for your guild's events on the Calendar.",
            "discord_url": "The public invite/link to your channel, shown as a button on your guild page.",
            "discord_webhook_url": (
                "A private Discord webhook for your channel. Don't paste your public invite link here. "
                "Blank = nothing posts to your channel."
            ),
        }

    # Accepted Discord webhook hosts. A mis-pasted public invite link (or any other
    # URL) is rejected here so a bad webhook surfaces at save time instead of failing
    # silently later (the broadcast is best-effort — logged, never shown to the lead).
    _WEBHOOK_PREFIXES = (
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
    )

    #: Posted beside the location lights switch (#892), so an unchecked box means "off" only when the
    #: switch was on the page. A Guild Settings tab loaded before #892 posts neither, and its first
    #: autosave must not turn the guild's lights off.
    LIGHTS_MARKER = "location_lights_shown"

    def clean_show_location_status(self) -> bool:
        """The posted switch when it was on the page, else the guild's current value."""
        if self.LIGHTS_MARKER not in self.data:
            return bool(self.instance.show_location_status)
        return bool(self.cleaned_data["show_location_status"])

    #: The same for the class posts switch (#1868).
    CLASS_POSTS_MARKER = "class_posts_shown"

    def clean_makes_class_posts(self) -> bool:
        """The posted switch when it was on the page, else the guild's current value."""
        if self.CLASS_POSTS_MARKER not in self.data:
            return bool(self.instance.makes_class_posts)
        return bool(self.cleaned_data["makes_class_posts"])

    def clean_meeting_cadence(self) -> str:
        # An omitted/blank cadence means "no regular meeting", not an empty string.
        return self.cleaned_data.get("meeting_cadence") or Guild.MeetingCadence.NONE

    def clean_wishlist(self) -> str:
        """The Markdown wishlist, refused when over the rich text size limit."""
        return limit_rich_text(self.cleaned_data.get("wishlist") or "")

    #: The field error for a new or changed donate link that is not a Stripe payment link (#1386).
    DONATE_LINK_ERROR = (
        "Use a Stripe payment link: one starting with https://buy.stripe.com/ or https://donate.stripe.com/."
    )

    def clean_donate_url(self) -> str:
        """The donate link, refused when a new or changed value is not a Stripe payment link.

        A link already saved is kept as it is (Printmaking's Venmo link, saved before #1386),
        so a guild that never touches the field keeps saving.
        """
        url = self.cleaned_data.get("donate_url") or ""
        if url and url != self.instance.donate_url and not Guild.is_stripe_donate_link(url):
            raise forms.ValidationError(self.DONATE_LINK_ERROR)
        return url

    def clean_faq_label(self) -> str:
        # A blank label falls back to the default heading rather than an empty string,
        # so the FAQ section always has a visible title.
        return (self.cleaned_data.get("faq_label") or "").strip() or "FAQ"

    def clean_youtube_url(self) -> str:
        """Accept only a YouTube link (or blank) for the guild's own video.

        This field embeds a player, so unlike the FAQ rows next to it (which take any
        provider the registry knows and link out to the rest), an Instagram or Facebook
        link here has nothing to render. Without this the page just showed nothing:
        the template filter was the only gate, and it fails silently.
        """
        from classes.video_providers import validate_youtube_url

        return validate_youtube_url(self.cleaned_data.get("youtube_url"))

    def clean_calendar_url(self) -> str:
        """Accept only an iCal feed (or blank), so the nightly sync is not handed a page it cannot read.

        A Google Calendar link must be the calendar's ``/calendar/ical/...ics`` secret address;
        a single event link or the calendar's web page is refused (Tech Guild's single event
        link failed the sync every night, #1093). Another host's feed is judged leniently: it
        passes when it ends in ``.ics``, mentions ``ical`` anywhere, is an iCloud published
        calendar (``/published/``, no extension) or is an ``?export`` link (Nextcloud).
        """
        url = (self.cleaned_data.get("calendar_url") or "").strip()
        if not url:
            return url
        parts = urlsplit(url)
        path = parts.path.lower()
        if (parts.hostname or "").lower() == "calendar.google.com":
            is_feed = "/calendar/ical/" in path and path.endswith(".ics")
        else:
            is_feed = (
                path.endswith(".ics")
                or "ical" in url.lower()
                or path.startswith("/published/")
                or "export" in parse_qs(parts.query, keep_blank_values=True)
            )
        if not is_feed:
            raise forms.ValidationError(
                "That link is not a calendar feed. In Google Calendar, open your calendar's settings "
                'and copy the "Secret address in iCal format". It ends in .ics.'
            )
        return url

    def clean_discord_webhook_url(self) -> str:
        """Validate the webhook is a Discord webhook URL (or blank).

        Blank is allowed (the guild simply posts nothing to its own channel). A
        non-blank value must be a Discord webhook — not the public invite link that
        belongs in the separate ``discord_url`` field — so a lead never publishes a
        secret webhook on the public guild page or saves a URL that silently fails.
        """
        url = (self.cleaned_data.get("discord_webhook_url") or "").strip()
        if url and not url.startswith(self._WEBHOOK_PREFIXES):
            raise forms.ValidationError(
                "That doesn't look like a Discord webhook. Paste the private webhook URL "
                "(https://discord.com/api/webhooks/...), not your channel's public invite link."
            )
        return url

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        from classes.models import ClassOffering

        # Blank is accepted and coerced back to "FAQ" in clean_faq_label, so leaving it
        # empty never blocks a save of the rest of the form.
        self.fields["faq_label"].required = False

        featured = cast(forms.ModelChoiceField, self.fields["featured_class"])
        if self.instance and self.instance.pk:
            # Only runs a member could still sign up for; a saved pick stays valid so
            # the rest of the form never blocks on a stale spotlight.
            pks = set(ClassOffering.objects.bookable().listed_under(guild=self.instance).values_list("pk", flat=True))
            if self.instance.featured_class_id:
                pks.add(self.instance.featured_class_id)
            queryset = ClassOffering.objects.filter(pk__in=pks).order_by("title")
        else:
            queryset = ClassOffering.objects.none()
        self.fields["featured_class"] = _FeaturedClassChoiceField(
            queryset=queryset, required=False, label=featured.label, help_text=featured.help_text
        )

        # Seed the time dropdown from the stored 24h meeting_time, preserving an
        # off-grid value (not on the half hour, or outside 6 AM–9:30 PM) as its own option.
        existing = self.instance.meeting_time if self.instance and self.instance.pk else None
        if existing is not None:
            key = existing.strftime("%H:%M")
            choices = list(_MEETING_TIME_CHOICES)
            if key not in {value for value, _ in choices}:
                choices.append((key, _meeting_time_label(existing.hour, existing.minute)))
            field = cast(forms.ChoiceField, self.fields["meeting_time_choice"])
            field.choices = choices
            field.initial = key

    def save(self, commit: bool = True) -> Guild:
        guild = super().save(commit=False)
        choice = self.cleaned_data.get("meeting_time_choice")
        if choice:
            hour_str, minute_str = choice.split(":")
            guild.meeting_time = time(int(hour_str), int(minute_str))
        else:
            guild.meeting_time = None
        if commit:
            guild.save()
        return guild


HERO_CROP_MAX_PX = 100_000


class _HeroCropMixin:
    """Adds a hidden ``hero_crop`` JSON field bound to a row's four ``hero_crop_*`` ints.

    The class composer's mixin (``classes.forms._HeroCropMixin``), copied rather than imported
    so the hub never depends on the class forms; the event composer and the member photo forms
    share it. ``static/js/hero_cropper.js`` writes the crop box to this field as
    ``{"x": int, "y": int, "w": int, "h": int}`` in source pixels, or an empty string when
    nobody cropped; :meth:`apply_hero_crop_to_instance` lands the four ints on the event after
    ``save(commit=False)``. A saved box is pre-filled unless ``prefill`` is off, so an untouched
    cropper posts the box the row already has.
    """

    fields: dict[str, forms.Field]
    cleaned_data: dict[str, Any]
    instance: HeroCropModel

    def add_hero_crop_field(self, *, prefill: bool = True) -> None:
        instance = self.instance
        initial = ""
        if prefill and instance.pk and instance.hero_crop_w and instance.hero_crop_h:
            initial = json.dumps(
                {
                    "x": instance.hero_crop_x or 0,
                    "y": instance.hero_crop_y or 0,
                    "w": instance.hero_crop_w,
                    "h": instance.hero_crop_h,
                }
            )
        self.fields["hero_crop"] = forms.CharField(
            required=False,
            initial=initial,
            widget=forms.HiddenInput(attrs={"data-hero-crop-input": ""}),
        )

    def clean_hero_crop(self) -> dict[str, int] | None:
        raw = (self.cleaned_data.get("hero_crop") or "").strip()
        if not raw:
            return None
        try:
            data = json.loads(raw)
            x = int(data["x"])
            y = int(data["y"])
            w = int(data["w"])
            h = int(data["h"])
        except (ValueError, KeyError, TypeError):
            raise forms.ValidationError("Crop box is malformed; clear it and try again.") from None
        if w <= 0 or h <= 0 or x < 0 or y < 0:
            raise forms.ValidationError("Crop box must be a positive rectangle.")
        # No photo is this large; a crafted box past it would overflow the integer columns (#1814).
        if max(x, y, w, h) > HERO_CROP_MAX_PX:
            raise forms.ValidationError("Crop box is larger than any photo; clear it and try again.")
        return {"x": x, "y": y, "w": w, "h": h}

    def apply_hero_crop_to_instance(self, event: CommunityEvent) -> None:
        """Land the posted box on ``event``; an empty post leaves the stored box alone."""
        crop = self.cleaned_data.get("hero_crop")
        if crop is None:
            return
        event.hero_crop_x = crop["x"]
        event.hero_crop_y = crop["y"]
        event.hero_crop_w = crop["w"]
        event.hero_crop_h = crop["h"]


class MemberPhotoFormBase(_HeroCropMixin, forms.ModelForm):
    """Base for member forms carrying ``profile_photo``: a rejected photo never costs the text edits.

    A photo that fails validation (too large, not an image) used to fail the whole form and throw
    away everything else the member had typed. Every editor of the member photo — the settings
    page and the teaching portal's Instructor Profile tab — snapshots the existing photo here so
    its view can persist the text fields and flag only the photo.

    Both also carry the square crop box (#1814) in the hidden ``hero_crop`` field the crop frame
    writes. It starts empty: the saved box rides on the Adjust photo button instead
    (``Member.photo_crop_json``), so a page saved without touching the photo never re-frames it.
    A posted box lands through ``Member.set_photo_crop`` on a full save only; the rescue save
    drops it with the rejected photo it was drawn on.

    Has no ``Meta`` of its own; subclasses declare the model and fields.
    """

    instance: Member

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._initial_photo = self.instance.profile_photo if self.instance and self.instance.pk else None
        self.add_hero_crop_field(prefill=False)

    def save(self, commit: bool = True) -> Member:
        crop = self.cleaned_data.get("hero_crop")
        if crop is not None:
            self.instance.set_photo_crop(crop)
        return super().save(commit=commit)

    def clean_hero_crop(self) -> dict[str, int] | None:
        """The shared box checks, plus square: a member photo is always cut square (#1814)."""
        crop = super().clean_hero_crop()
        if crop is not None and crop["w"] != crop["h"]:
            raise forms.ValidationError("A member photo's crop must be square; clear it and try again.")
        return crop

    def _apply_photo_safe_extras(self, member: Member) -> None:
        """Hook: fold in any non-model-field state before the rescue save. No-op by default."""
        return None

    @property
    def has_only_photo_errors(self) -> bool:
        """True when every validation error is confined to the profile photo field.

        Lets the view persist the member's other edits even though the new photo was rejected —
        losing those edits was the bug.
        """
        return bool(self.errors) and set(self.errors) <= {"profile_photo", "hero_crop"}

    @property
    def photo_error(self) -> str:
        """The first profile-photo error message (or the crop box's), for the 'photo not saved' notice."""
        return str((self.errors.get("profile_photo") or self.errors["hero_crop"])[0])

    def save_keeping_existing_photo(self) -> Member:
        """Persist the other edits while discarding an invalid photo upload.

        Only called when :attr:`has_only_photo_errors` — the valid fields are already applied to
        ``self.instance`` by the form's clean pass, so we restore the member's existing photo
        (dropping the rejected upload) and save. ``save()`` can't be used because the form did
        not fully validate.
        """
        member = self.instance
        member.profile_photo = self._initial_photo
        self._apply_photo_safe_extras(member)
        member.save()
        return member


class InstructorProfileForm(MemberPhotoFormBase):
    """The teaching portal's Instructor Profile tab: the member photo and the instructor bio.

    A second door onto two fields the settings page also edits, not a move — an instructor
    should not have to leave the portal to write the bio their public page shows. The photo is
    the *shared* member photo (the directory uses it too), which the label says out loud.
    """

    class Meta:
        model = Member
        fields = ["profile_photo", "instructor_bio"]
        widgets = {
            "instructor_bio": forms.Textarea(
                attrs={"rows": 5, "placeholder": "What you teach, your background, how you like to run a class..."}
            ),
        }
        labels = {
            # Names it as the shared member photo, not an instructor-only one.
            "profile_photo": "Your member photo",
            "instructor_bio": "About me as an instructor",
        }
        help_texts = {
            "instructor_bio": "Shown on your public instructor page.",
        }


def name_shown_examples(member: Member) -> dict[str, str]:
    """Each Name other members see choice as this member's own names would read: ``{"initial": 'Shows as
    "Wren (Quinn A.)"', ...}``, so the choice is made from the result, not a description of it."""
    preferred, legal = member.preferred_name, member.full_legal_name
    return {
        Member.NameShown.PREFERRED: f'Shows as "{(preferred or legal).strip()}"',
        Member.NameShown.INITIAL: f'Shows as "{member_label(preferred, legal, form="initial")}"',
        Member.NameShown.FULL: f'Shows as "{member_label(preferred, legal, form="full")}"',
    }


class NameShownFieldMixin:
    """Name other members see on a member form: a post without it (an older page, a partial save) keeps
    the member's choice instead of failing as a missing answer."""

    instance: Member
    cleaned_data: dict[str, Any]

    def _make_name_shown_optional(self, fields: dict[str, forms.Field]) -> None:
        fields["name_shown_to_members"].required = False

    def clean_name_shown_to_members(self) -> str:
        return self.cleaned_data.get("name_shown_to_members") or self.instance.name_shown_to_members


class ProfileSettingsForm(NameShownFieldMixin, MemberPhotoFormBase):
    """Form for editing member profile fields plus per-field directory visibility."""

    instance: Member

    VISIBILITY_PREFIX = "show_"

    # Yes/No radio over the boolean model field. Not required and coerced with
    # ``empty_value=False`` so a POST without the field (older clients, tests) means "No".
    marketing_opt_in = forms.TypedChoiceField(
        required=False,
        coerce=lambda value: value == "True",
        # django-stubs types empty_value as str | None, but TypedChoiceField accepts any
        # sentinel at runtime — False keeps cleaned_data a plain bool.
        empty_value=False,  # type: ignore[arg-type]
        choices=(
            (
                True,
                "Yes, please contact me about Past Lives Makerspace marketing opportunities to "
                "highlight my art/business (Instagram, website, email newsletter, etc.).",
            ),
            (False, "No thanks."),
        ),
        widget=forms.RadioSelect,
        label="Marketing opportunities",
    )

    # The birthday (#1956): a month and a day that go together, and a year that may stay empty.
    birth_month = forms.TypedChoiceField(
        required=False,
        coerce=int,
        empty_value=None,
        choices=[("", "Month"), *MONTHS.items()],
        widget=forms.Select(attrs={"aria-label": "Birthday month"}),
    )
    birth_day = forms.TypedChoiceField(
        required=False,
        coerce=int,
        empty_value=None,
        choices=[("", "Day"), *((day, str(day)) for day in range(1, 32))],
        widget=forms.Select(attrs={"aria-label": "Birthday day"}),
    )
    birth_year = forms.IntegerField(
        required=False,
        min_value=1900,
        max_value=9999,
        widget=forms.TextInput(
            attrs={
                "aria-label": "Birth year, optional",
                "placeholder": "Year (optional)",
                "inputmode": "numeric",
                "maxlength": "4",
            }
        ),
        error_messages={
            "invalid": "Enter the year as four digits, like 1990.",
            "min_value": "Enter the year as four digits, like 1990.",
            "max_value": "Enter the year as four digits, like 1990.",
        },
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Admins, Guild Leads, and Instructors are always listed —
        # the field gets force-true on save and is shown disabled with a note.
        if self.instance and self.instance.pk and self.instance.must_be_listed_in_directory:
            field = self.fields["show_in_directory"]
            field.disabled = True
            field.initial = True
            field.help_text = "Your role (admin, guild lead, or instructor) requires a public profile."

        self._make_name_shown_optional(self.fields)
        self.name_shown_examples = name_shown_examples(self.instance)

        for field_name in Member.DIRECTORY_TOGGLEABLE_FIELDS:
            self.fields[f"{self.VISIBILITY_PREFIX}{field_name}"] = forms.BooleanField(
                required=False,
                initial=self.instance.is_public(field_name),
                label=f"Show {field_name.replace('_', ' ')} on my directory card",
            )

    def clean(self) -> dict[str, Any]:
        """Hold the birthday together once each of its parts is valid by itself.

        A post with no birthday row in it (a page opened before the row existed) keeps the saved
        birthday and its switch, instead of reading as the member clearing them.
        """
        cleaned = cast(dict[str, Any], super().clean())
        if self.add_prefix("birth_month") not in self.data:
            for name in ("birth_month", "birth_day", "birth_year"):
                cleaned[name] = getattr(self.instance, name)
            cleaned[f"{self.VISIBILITY_PREFIX}birthday"] = self.instance.is_public("birthday")
            return cleaned
        if not {"birth_month", "birth_day", "birth_year"} & set(self.errors):
            self._check_birthday(cleaned["birth_month"], cleaned["birth_day"], cleaned["birth_year"])
        return cleaned

    def _check_birthday(self, month: int | None, day: int | None, year: int | None) -> None:
        """Refuse half a birthday, a date that does not exist and one that has not happened yet."""
        if month is None and day is None:
            if year is not None:
                self.add_error("birth_year", "Pick a month and day to go with the year.")
            return
        if month is None:
            self.add_error("birth_month", "Pick a month to go with the day.")
            return
        if day is None:
            self.add_error("birth_day", "Pick a day to go with the month.")
            return
        try:
            # With no year any leap year does, so February 29 is accepted.
            born = date(2000 if year is None else year, month, day)
        except ValueError:
            shown = f"{MONTHS[month]} {day}" if year is None else f"{MONTHS[month]} {day}, {year}"
            self.add_error("birth_day", f"{shown} is not a real date.")
            return
        if year is not None and born > timezone.localdate():
            self.add_error("birth_year", "That date has not happened yet.")

    def _apply_directory_fields(self, member: Member) -> None:
        """Force-list privileged roles and fold the visibility toggles into JSON."""
        if member.must_be_listed_in_directory:
            member.show_in_directory = True
        member.directory_visibility = {
            field_name: bool(self.cleaned_data[f"{self.VISIBILITY_PREFIX}{field_name}"])
            for field_name in Member.DIRECTORY_TOGGLEABLE_FIELDS
        }

    def save(self, commit: bool = True) -> Member:
        member = super().save(commit=False)
        self._apply_directory_fields(member)
        if commit:
            member.save()
        return member

    def _apply_photo_safe_extras(self, member: Member) -> None:
        """The visibility toggles are not model fields, so the rescue save has to fold them in too."""
        self._apply_directory_fields(member)

    class Meta:
        model = Member
        fields = [
            "preferred_name",
            "pronouns",
            "phone",
            "discord_handle",
            "about_me",
            "birth_month",
            "birth_day",
            "birth_year",
            "profile_photo",
            "show_in_directory",
            "name_shown_to_members",
            "show_on_space_map",
            "open_for_commissions",
            "commission_note",
            "marketing_opt_in",
            "instructor_bio",
        ]
        widgets = {
            "name_shown_to_members": forms.RadioSelect,
            "preferred_name": forms.TextInput(attrs={"placeholder": "What should we call you?"}),
            "pronouns": forms.TextInput(attrs={"placeholder": "e.g. she/her, they/them"}),
            "phone": forms.TextInput(attrs={"placeholder": "(optional)"}),
            "discord_handle": forms.TextInput(attrs={"placeholder": "@username"}),
            "about_me": forms.Textarea(attrs={"rows": 3, "placeholder": "Tell other members a bit about yourself..."}),
            "commission_note": forms.Textarea(
                attrs={
                    "rows": 2,
                    "placeholder": "e.g. Small custom woodworking, websites, AI consulting — happy to chat!",
                }
            ),
            "instructor_bio": forms.Textarea(
                attrs={"rows": 4, "placeholder": "What you teach, your background, how you like to run a class..."}
            ),
        }
        labels = {
            "show_in_directory": "Show me in the member directory",
            "show_on_space_map": "Show me on the Spaces map",
            "name_shown_to_members": "What other members see",
            "discord_handle": "Discord",
            "about_me": "About me",
            "profile_photo": "Profile photo",
            "open_for_commissions": "Open for commissions",
            "commission_note": "What kind of work do you welcome?",
            "instructor_bio": "About me as an instructor",
        }
        help_texts = {
            "profile_photo": "Optional. Shown next to your name in the member directory. Max 5 MB.",
            "instructor_bio": "Shown on your public instructor page.",
        }


class MemberContactForm(forms.ModelForm):
    """A single labeled contact row on the profile settings page (mirrors ``GuildLinkForm``)."""

    class Meta:
        model = MemberContact
        fields = ["label", "value", "show_in_directory", "show_on_instructor_page", "sort_order", "kind"]
        widgets = {
            "label": forms.TextInput(attrs={"placeholder": "e.g. Website, Instagram, Booking email"}),
            "value": forms.TextInput(attrs={"placeholder": "https://…, @handle, or you@example.com"}),
            "sort_order": forms.HiddenInput(),
            "kind": forms.HiddenInput(),
        }
        labels = {
            "show_in_directory": "Show in member directory",
            "show_on_instructor_page": "Show on instructor page",
        }

    def has_changed(self) -> bool:
        """Ignore a kind-only change so an untouched "+ Add" row never blocks the save.

        Each section's add-button stamps the cloned row's hidden ``kind`` the moment the
        row is created, which would otherwise make an abandoned blank row count as
        "changed" and fail required-field validation on save.
        """
        return bool(set(self.changed_data) - {"kind"})


MemberContactFormSet = forms.inlineformset_factory(
    Member, MemberContact, form=MemberContactForm, extra=0, can_delete=True
)


class InstructorContactForm(MemberContactForm):
    """A contact row edited from the teaching portal's Instructor Profile tab.

    Same row as the settings page edits, with one difference: a row added *here* is on the
    instructor page by default, because that is the only list this tab shows. An existing row
    keeps whatever the member already chose.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.pk is None:
            self.fields["show_on_instructor_page"].initial = True


InstructorContactFormSet = forms.inlineformset_factory(
    Member, MemberContact, form=InstructorContactForm, extra=0, can_delete=True
)


class MemberSkillForm(forms.Form):
    """Add a single skill to a member's profile, with optional years of experience."""

    skill = forms.ModelChoiceField(queryset=Skill.objects.none())
    years_experience = forms.IntegerField(required=False, min_value=0, max_value=99)

    def __init__(self, *args: Any, member: Member, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.member = member
        self.fields["skill"].queryset = Skill.objects.filter(status=Skill.Status.APPROVED)  # type: ignore[attr-defined]

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        skill = cleaned.get("skill")
        if skill and self.member.skills.filter(skill=skill).exists():
            raise forms.ValidationError("You've already listed that skill.")
        if self.member.skills.count() >= Member.MAX_SKILLS:
            raise forms.ValidationError(f"You can list up to {Member.MAX_SKILLS} skills.")
        return cleaned

    def save(self) -> MemberSkill:
        return MemberSkill.objects.create(
            member=self.member,
            skill=self.cleaned_data["skill"],
            years_experience=self.cleaned_data.get("years_experience"),
        )


class SkillSuggestionForm(forms.Form):
    """Suggest a new skill not yet in the vocabulary; created pending admin approval."""

    name = forms.CharField(max_length=80)

    def __init__(self, *args: Any, member: Member, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.member = member

    def clean_name(self) -> str:
        name = self.cleaned_data["name"].strip()
        if Skill.objects.filter(name__iexact=name).exists():
            raise forms.ValidationError("That skill already exists — pick it from the list instead.")
        return name

    def save(self) -> MemberSkill:
        name = self.cleaned_data["name"]
        category, _ = SkillCategory.objects.get_or_create(
            slug="suggested", defaults={"name": "Suggested", "sort_order": 999}
        )
        skill = Skill.objects.create(
            name=name,
            slug=slugify(name),
            category=category,
            status=Skill.Status.PENDING,
            suggested_by=self.member,
        )
        return MemberSkill.objects.create(member=self.member, skill=skill)


class DeleteAccountConfirmForm(forms.Form):
    """Requires typing DELETE exactly to confirm irreversible self-service deletion."""

    CONFIRM_TEXT = "DELETE"

    confirm_text = forms.CharField(
        label="Type DELETE to confirm",
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )

    def clean_confirm_text(self) -> str:
        value = self.cleaned_data["confirm_text"].strip()
        if value != self.CONFIRM_TEXT:
            raise forms.ValidationError("Type DELETE (all capitals) to confirm.")
        return value


class NotificationEmailForm(forms.Form):
    """Pick which verified address event-driven notification emails go to.

    Choices are built per-user in ``__init__`` from the user's VERIFIED allauth
    ``EmailAddress`` rows plus a blank "Primary email (default)" option, so an
    unverified or foreign address can never validate. This form is the only write
    path for ``Member.notification_email`` — the model field itself stays a plain
    ``EmailField`` (validation lives here, per the house rule).
    """

    notification_email = forms.ChoiceField(
        required=False,
        label="Send notifications to",
    )

    def __init__(self, user: User, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.user = user
        from allauth.account.models import EmailAddress

        verified = EmailAddress.objects.filter(user=user, verified=True).order_by("email")
        cast(forms.ChoiceField, self.fields["notification_email"]).choices = [("", "Primary email (default)")] + [
            (ea.email, ea.email) for ea in verified
        ]

    def save(self) -> None:
        """Write the chosen address onto the user's member ("" = follow the primary)."""
        member = self.user.member
        member.notification_email = self.cleaned_data["notification_email"]
        member.save(update_fields=["notification_email"])


class MemberAgreementForm(forms.Form):
    """Require explicit consent before recording a member's agreement."""

    agree = forms.BooleanField(
        required=True,
        label="I have read and agree to the Member Agreement.",
        widget=forms.CheckboxInput(attrs={"x-model": "agreed"}),
        error_messages={"required": "You must check the box to agree."},
    )


class EquipmentAgreementForm(forms.Form):
    """An equipment's usage agreement consent (#734): the Member Agreement's checkbox beside the version read.

    ``fingerprint`` is the :attr:`Equipment.usage_agreement_fingerprint` the modal showed, so
    :meth:`Equipment.record_agreement` can refuse a version that changed while the member read it.
    """

    agree = forms.BooleanField(
        required=True,
        label="I have read and agree to the usage agreement.",
        widget=forms.CheckboxInput(attrs={"x-model": "agreed"}),
        error_messages={"required": "Check the box to agree to the usage agreement."},
    )
    fingerprint = forms.CharField(required=False, widget=forms.HiddenInput)


class GuildUpdatesPromptForm(forms.Form):
    """Validates the first-login guild updates picks (active guild pks only).

    Validation only — the template renders the toggle rows itself (service-built grid,
    same as the notifications matrix and the settings Guilds tab), so the field's
    widget is a hidden multi-select rather than a rendered control. An inactive or
    bogus pk fails with a single plain message; real members can't reach that state
    from the UI.
    """

    guilds = forms.ModelMultipleChoiceField(
        queryset=Guild.objects.filter(is_active=True),
        required=False,
        widget=forms.MultipleHiddenInput,
        error_messages={
            "invalid_choice": "Pick guilds from the list.",
            "invalid_pk_value": "Pick guilds from the list.",
            "invalid_list": "Pick guilds from the list.",
        },
    )


# Feedback photo limits. Per-photo size reuses settings.MAX_UPLOAD_IMAGE_BYTES via
# core.validators.validate_image_size; these two are deliberately module constants
# (not settings) — they exist for email deliverability, not deployment tuning.
MAX_FEEDBACK_PHOTOS = 5
MAX_FEEDBACK_PHOTO_TOTAL_BYTES = 15 * 1024 * 1024


class MultiplePhotoInput(forms.ClearableFileInput):
    """File input that accepts several files at once (Django's documented multi-file pattern)."""

    allow_multiple_selected = True


class MultiplePhotoField(forms.FileField):
    """Optional multi-image upload — every file must be a real image under the per-image cap.

    Django's ``FileField.clean`` handles one file; this maps it over the list the
    multi-select widget produces. Each file is delegated to ``forms.ImageField`` so
    it gets the same Pillow verification a normal image field would (a renamed
    ``.txt`` fails loudly), plus ``validate_image_size`` for the per-file byte cap.
    """

    widget = MultiplePhotoInput

    def clean(self, data: Any, initial: Any = None) -> list[UploadedFile]:
        files = list(data) if isinstance(data, (list, tuple)) else ([data] if data else [])
        if not files and self.required:
            raise forms.ValidationError(self.error_messages["required"], code="required")
        single = forms.ImageField(validators=[validate_image_size])
        cleaned: list[UploadedFile] = []
        errors: list[forms.ValidationError] = []
        for item in files:
            try:
                cleaned.append(single.clean(item, initial))
            except forms.ValidationError as exc:
                # Name the offender and keep going, so one round trip surfaces every problem.
                name = getattr(item, "name", None) or "file"
                errors.extend(forms.ValidationError(f"{name}: {message}") for message in exc.messages)
        if errors:
            raise forms.ValidationError(errors)
        return cleaned


def feedback_photos_help() -> str:
    """The photo field's hint, derived from the real caps so the copy can never lie.

    The per photo cap is env tunable via MAX_UPLOAD_IMAGE_BYTES.
    """
    per_photo_mb = settings.MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)
    total_mb = MAX_FEEDBACK_PHOTO_TOTAL_BYTES // (1024 * 1024)
    return (
        f"Attach up to {MAX_FEEDBACK_PHOTOS} photos or screenshots. {per_photo_mb} MB each, {total_mb} MB total. "
        "If the form shows an error, please pick your photos again before resending."
    )


def clean_feedback_photos(photos: list[UploadedFile]) -> list[UploadedFile]:
    """Enforce the feedback photo count and combined size caps with plain messages.

    Shared by the Feedback form and a comment's photos, so both take the same photos.
    """
    if len(photos) > MAX_FEEDBACK_PHOTOS:
        raise forms.ValidationError(
            f"You can attach up to {MAX_FEEDBACK_PHOTOS} photos. Please remove some and try again."
        )
    # A cleaned upload always has a size; the stubs type it int | None for unsaved files.
    total_bytes = sum(cast(int, photo.size) for photo in photos)
    if total_bytes > MAX_FEEDBACK_PHOTO_TOTAL_BYTES:
        limit_mb = MAX_FEEDBACK_PHOTO_TOTAL_BYTES // (1024 * 1024)
        raise forms.ValidationError(f"Your photos add up to too much. Please keep the total under {limit_mb} MB.")
    return photos


class BetaFeedbackForm(forms.Form):
    """Form for submitting feedback (bug reports, feature requests, general feedback)."""

    CATEGORY_CHOICES = FeedbackRequest.Category.choices

    category = forms.ChoiceField(choices=CATEGORY_CHOICES, label="Category")
    subject = forms.CharField(max_length=200, label="Subject")
    message = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 6, "placeholder": "Describe your issue or idea..."}), label="Message"
    )
    photos = MultiplePhotoField(
        required=False,
        label="Photos (optional)",
        widget=MultiplePhotoInput(attrs={"accept": "image/*"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["photos"].help_text = feedback_photos_help()

    @classmethod
    def preselected(cls, category: str) -> BetaFeedbackForm:
        """An empty form with ``category`` already chosen when it names a real one (``?category=``).

        The Spotlight's Suggest a feature and Report a bug link here with ``?category=feature`` and
        ``?category=bug`` (#709); anything else leaves the select at its first choice, as a bare
        visit does.
        """
        initial = {"category": category} if category in FeedbackRequest.Category.values else {}
        return cls(initial=initial)

    def clean_photos(self) -> list[UploadedFile]:
        """Enforce the photo count and combined-size caps with plain messages."""
        return clean_feedback_photos(self.cleaned_data["photos"])

    def submit(self, *, user: User) -> FeedbackRequest:
        """Save the request with its photos (#693), then email the Webmasters.

        The row is written first, so a failed email never loses what the sender wrote.
        """
        feedback_request = FeedbackRequest.submit(
            user=user,
            category=self.cleaned_data["category"],
            subject=self.cleaned_data["subject"],
            message=self.cleaned_data["message"],
            photos=self.cleaned_data["photos"],
        )
        self.send(user=user, feedback_request=feedback_request)
        return feedback_request

    def send(self, *, user: User, feedback_request: FeedbackRequest) -> None:
        """Email the new request to the Webmasters, linking the saved request.

        The Webmasters are the ``WEBMASTER`` capability holders (the same people a sender's
        comment notifies), never a settings email list. With nobody holding it the email is
        logged and dropped; the request is saved either way. Routes through the
        ``core.email.send`` choke-point (Decision 8) so the send is audited in
        ``TransactionalEmailLog``. Best-effort: a failed feedback email is logged but must not
        500 the feedback page.
        """
        from core.email import Attachment
        from core.email import send as send_email
        from core.events.resolvers import webmasters

        to = [recipient.email for recipient, _reason in webmasters({}) if recipient.email]
        if not to:
            logger.info("Feedback request %s saved; no Webmaster to email it to.", feedback_request.pk)
            return
        category_label = dict(self.CATEGORY_CHOICES)[self.cleaned_data["category"]]
        subject = f"[{category_label}] {self.cleaned_data['subject']}"
        photos: list[UploadedFile] = self.cleaned_data["photos"]
        # The count line makes a stripped-attachment situation visible to the reader.
        photos_line = f"Photos attached: {len(photos)}\n" if photos else ""
        # Webmasters read it: staff see the legal name beside the preferred one.
        member = getattr(user, "member", None)
        sender_name = (member.staff_label if member is not None else "") or user_display_name(user)
        sender = f"{sender_name} ({user.email})" if sender_name else user.email
        body = (
            f"From: {sender}\nCategory: {category_label}\n{photos_line}"
            f"In the Feedback inbox: {feedback_request.inbox_url}\n\n{self.cleaned_data['message']}"
        )
        attachments: list[Attachment] = []
        for photo in photos:
            photo.seek(0)  # ImageField's Pillow verification may leave the pointer mid-file.
            # ImageField.to_python rewrote content_type from the verified image format;
            # octet-stream is only the fallback for a format Pillow knows but MIME doesn't.
            attachments.append((photo.name or "photo", photo.read(), photo.content_type or "application/octet-stream"))
        send_email(
            to=to,
            subject=subject,
            trigger_kind="hub.beta_feedback",
            text_body=body,
            best_effort=True,
            attachments=attachments or None,
        )


class ThreadMessageForm(forms.Form):
    """One message on a shared thread (``core.threads``), with photos, from either side.

    The photos take the Feedback form's field and caps. A page that shows several threads
    passes an ``auto_id`` per thread so each composer's ids stay apart.
    """

    body = forms.CharField(label="Message", widget=forms.Textarea(attrs={"rows": 3}))
    photos = MultiplePhotoField(
        required=False,
        label="Photos (optional)",
        widget=MultiplePhotoInput(attrs={"accept": "image/*"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["photos"].help_text = feedback_photos_help()

    def clean_photos(self) -> list[UploadedFile]:
        """Enforce the photo count and combined-size caps with plain messages."""
        return clean_feedback_photos(self.cleaned_data["photos"])

    def error_summary(self) -> str:
        """Every error as one sentence run, for a page that redirects with a message."""
        return " ".join(str(message) for messages in self.errors.values() for message in messages)


class ThreadMessageEditForm(forms.Form):
    """An edit of one posted thread message (#1140): its new text and the photos to take off it.

    Posting's rule holds: some text, or at least one photo kept. ``photo_ids`` are the message's
    photos, the only values ``remove_photos`` accepts. A kiln message passes ``body_max_length``
    (its posting box's cap); thread messages have none.
    """

    body = forms.CharField(required=False, label="Message", widget=forms.Textarea(attrs={"rows": 3}))
    remove_photos = forms.TypedMultipleChoiceField(coerce=int, required=False, choices=())

    def __init__(self, *args: Any, photo_ids: Sequence[int], body_max_length: int | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.photo_ids = list(photo_ids)
        cast("forms.TypedMultipleChoiceField", self.fields["remove_photos"]).choices = [
            (pk, pk) for pk in self.photo_ids
        ]
        if body_max_length is not None:
            body = cast("forms.CharField", self.fields["body"])
            body.max_length = body_max_length
            body.validators.append(MaxLengthValidator(body_max_length))
            body.widget.attrs["maxlength"] = str(body_max_length)

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        kept = set(self.photo_ids) - set(cleaned.get("remove_photos") or ())
        if "body" in cleaned and not cleaned["body"] and not kept:
            self.add_error("body", "Write something, or keep a photo.")
        return cleaned

    @property
    def removing_ids(self) -> set[int]:
        """The photos a refused edit had marked to remove, so the redrawn box keeps them marked."""
        if not self.is_bound:
            return set()
        posted = cast("QueryDict", self.data).getlist("remove_photos")
        return {int(value) for value in posted if value.isdigit()}

    def error_summary(self) -> str:
        """Every error as one sentence run, for a page that redirects with a message."""
        return " ".join(str(message) for messages in self.errors.values() for message in messages)


class FeedbackCommentForm(ThreadMessageForm):
    """One comment on a feedback request's thread: the shared thread's form, labelled Comment.

    Rendered once per request on the Feedback page, so the caller passes an ``auto_id`` that
    keeps each row's ids apart.
    """

    body = forms.CharField(label="Comment", widget=forms.Textarea(attrs={"rows": 3}))


class FeedbackRequestAdminForm(forms.Form):
    """An admin's status, optional comment and GitHub link for one request (#693).

    A plain form, not a ModelForm: a ModelForm writes the posted values onto the instance while
    validating, and :meth:`core.models.FeedbackRequest.apply_admin_update` needs the saved values
    to tell whether anything changed. A filled comment is posted to the thread with the save.
    """

    # Sized to what they hold (FRONTEND rule 28): feedback.css caps the select and the link.
    status = forms.ChoiceField(
        choices=FeedbackRequest.Status.choices,
        label="Status",
        widget=forms.Select(attrs={"class": "pl-feedback-admin__status"}),
    )
    comment = forms.CharField(required=False, label="Comment (optional)", widget=forms.Textarea(attrs={"rows": 3}))
    github_issue_url = forms.URLField(
        required=False,
        label="GitHub issue link",
        assume_scheme="https",
        widget=forms.URLInput(attrs={"class": "pl-feedback-admin__link"}),
    )

    def __init__(self, data: Any = None, *, feedback_request: FeedbackRequest) -> None:
        """Fill the form with ``feedback_request``'s saved values; general feedback offers only Received."""
        super().__init__(
            data,
            initial={"status": feedback_request.status, "github_issue_url": feedback_request.github_issue_url},
        )
        self.category = feedback_request.category
        self.current_status = feedback_request.status
        cast(forms.ChoiceField, self.fields["status"]).choices = self.status_choices(feedback_request)

    @staticmethod
    def status_choices(feedback_request: FeedbackRequest) -> list[tuple[str, str]]:
        """The statuses this request can take: general feedback Received or Closed; Not a bug only on a bug."""
        statuses = FeedbackRequest.Status
        if feedback_request.stays_received:
            return [(value, label) for value, label in statuses.choices if value in FeedbackRequest.FEEDBACK_STATUSES]
        if feedback_request.category != FeedbackRequest.Category.BUG:
            return [(value, label) for value, label in statuses.choices if value != statuses.NOT_A_BUG]
        return list(statuses.choices)

    def clean(self) -> dict[str, Any]:
        """Refuse what the model refuses (Not planned without a comment), in its words."""
        cleaned = cast(dict[str, Any], super().clean())
        status = cleaned.get("status")  # absent when the status itself failed validation
        if status is None:
            return cleaned
        refusal = FeedbackRequest.update_refusal(
            category=self.category, current_status=self.current_status, status=status, comment=cleaned["comment"]
        )
        if refusal is not None:
            self.add_error("comment", refusal)
        return cleaned


def _assignee_picker() -> tuple[list[tuple[str, str]], dict[str, User]]:
    """Every active account as a picker row (name, email as the note), and the lookup by picked label.

    A name two accounts share gets the email after it, so every label names one person.
    """
    from django.contrib.auth import get_user_model

    users = list(get_user_model().objects.filter(is_active=True).select_related("member"))
    named = sorted(((tidy_name(user_name_or_email(user)), user) for user in users), key=lambda row: row[0].casefold())
    counts = Counter(name.casefold() for name, _user in named)
    options: list[tuple[str, str]] = []
    lookup: dict[str, User] = {}
    for name, user in named:
        label = name if counts[name.casefold()] == 1 else f"{name} ({user.email})"
        options.append((label, user.email if user.email != label else ""))
        lookup[member_picker_key(label)] = user
    return options, lookup


class FeedbackAssignForm(forms.Form):
    """Assign To on a feedback request's page (#1678): any active account, member or not, admin or not.

    The search box over a list the page draws (``inquiryMemberPicker``, as the cubby Assign form):
    each row is the account's name with its email as the note, and the picked label is what posts.
    ``cleaned_data["assignee"]`` is the ``User``.
    """

    MEMBER_LIST_ID = "feedback-assign-people"
    NO_MATCH = "Nobody has that name. Pick a person from the list."

    assignee = forms.CharField(
        label="Person",
        max_length=300,
        widget=forms.TextInput(
            attrs={
                "role": "combobox",
                "aria-controls": MEMBER_LIST_ID,
                "aria-expanded": "true",
                "aria-autocomplete": "list",
                "autocomplete": "off",
                "spellcheck": "false",
                "placeholder": "Type a name",
                "data-member-picker-input": "",
            }
        ),
        error_messages={"required": "Pick a person from the list."},
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        #: (label, the email beside it) for each row of the list.
        self.member_options, self._users_by_key = _assignee_picker()

    def clean_assignee(self) -> User:
        user = self._users_by_key.get(member_picker_key(self.cleaned_data["assignee"]))
        if user is None:
            raise forms.ValidationError(self.NO_MATCH)
        return user


class FeedbackResolveForm(forms.Form):
    """The comment posted with Not a bug or Close from a request's admin page.

    Blank is allowed here; :meth:`core.models.FeedbackRequest.update_refusal` decides when a
    comment is required (Not a bug) and refuses in its own words.
    """

    comment = forms.CharField(required=False, label="Comment", widget=forms.Textarea(attrs={"rows": 5}))

    @classmethod
    def for_not_a_bug(cls) -> FeedbackResolveForm:
        """The Not a Bug modal's form: the opener already typed, and the box required in the browser too."""
        form = cls(initial={"comment": FeedbackRequest.NOT_A_BUG_OPENER}, auto_id="id_not_a_bug_%s")
        form.fields["comment"].widget.attrs["required"] = True
        return form

    @classmethod
    def for_close(cls) -> FeedbackResolveForm:
        """The Close modal's form: an optional, empty comment."""
        return cls(auto_id="id_close_%s")


class MemberAdminEditForm(NameShownFieldMixin, forms.ModelForm):
    """Admin-side Member edit form with a unified role dropdown.

    The `role` token doesn't map 1:1 to a model field — Member.apply_admin_role
    handles the fog_role/status/Instructor dispatch. This form only validates
    inputs; the view calls `member.apply_admin_role(cleaned_data["role"])`.
    """

    ROLE_CHOICES: list[tuple[str, str]] = [
        (Member.FogRole.ADMIN, "Admin"),
        (Member.FogRole.MEMBER, "Member"),
        (Member.ADMIN_ROLE_GUEST, "Guest"),
    ]

    role = forms.ChoiceField(
        choices=ROLE_CHOICES,
        label="Role",
        help_text=(
            "Admin / Member set the hierarchy role. Guild authority comes from leading or staffing a guild. "
            "Guest locks them out of the member site. "
            "Instructor is now a permission on the Permissions tab, not a role."
        ),
    )

    class Meta:
        model = Member
        fields = [
            "full_legal_name",
            "preferred_name",
            "pronouns",
            "discord_handle",
            "about_me",
            "status",
            "member_type",
            "show_in_directory",
            "name_shown_to_members",
        ]
        widgets = {
            "pronouns": forms.TextInput(attrs={"placeholder": "e.g. she/her, they/them"}),
        }
        labels = {"name_shown_to_members": "Name other members see"}
        help_texts = {
            "name_shown_to_members": "Staff always see both names. With no preferred name, members see the legal name.",
            "status": "Suspended locks them out of the member site.",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if removals_are_on():
            status = self.fields["status"]
            status.help_text = "Suspended locks them out of the member site and removes them from Discord at once."
        self._make_name_shown_optional(self.fields)
        if self.instance and self.instance.pk:
            self.fields["role"].initial = self._derive_initial_role(self.instance)

    @staticmethod
    def _derive_initial_role(member: Member) -> str:
        # Instructor is a permission now (Permissions tab), not a role — an instructor
        # shows as their underlying hierarchy role here.
        if member.status != Member.Status.ACTIVE:
            return Member.ADMIN_ROLE_GUEST
        return member.fog_role


class LeadershipAutosaveForm(forms.ModelForm):
    """Base for the Leadership Directory editor's typed fields, each of which saves by itself.

    Every widget carries ``data-autosave="<field>"``, which the editor script reads to post
    that one field when it changes. :meth:`for_field` narrows the form to the posted field,
    so a save validates and writes that field alone and never blanks a neighbour.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.widget.attrs["data-autosave"] = name

    @classmethod
    def for_field(
        cls, field: str, value: str, instance: LeadershipPage | LeadershipTab | LeadershipRole | LeadershipBadge
    ) -> Self | None:
        """This form over ``field`` alone, bound to ``value`` for ``instance``; None for a field it does not edit."""
        if field not in cast(list[str], cls._meta.fields):
            return None
        narrowed = cast("type[Self]", forms.modelform_factory(type(instance), form=cls, fields=[field]))
        return narrowed({field: value}, instance=instance)

    def editor_row(self) -> dict[str, Any]:
        """The saved row as JSON: its id and each field this form saved, which the editor keeps as last good values."""
        return {"id": self.instance.pk, **{name: getattr(self.instance, name) for name in self.fields}}


class LeadershipPageForm(LeadershipAutosaveForm):
    """The page title and lead line above the Leadership Directory's tabs, each saved as it changes.

    Their defaults live on :class:`LeadershipPage`; a blanked lead line hides its line on the
    page, and the title is required.
    """

    class Meta:
        model = LeadershipPage
        fields = ["hero_title", "hero_lead"]
        widgets = {"hero_lead": forms.Textarea(attrs={"rows": 2})}
        labels = {"hero_title": "Page title", "hero_lead": "Lead line"}


class LeadershipTabForm(LeadershipAutosaveForm):
    """A tab's title and intro on its pane in the editor, each saved as it changes."""

    class Meta:
        model = LeadershipTab
        fields = ["title", "intro"]
        widgets = {"intro": forms.Textarea(attrs={"rows": 2})}
        labels = {"title": "Tab title", "intro": "Intro"}


class LeadershipTabAddForm(forms.ModelForm):
    """The Add a Tab modal: a title and an optional intro for a new People tab, placed last."""

    class Meta:
        model = LeadershipTab
        fields = ["title", "intro"]
        widgets = {
            "title": forms.TextInput(attrs={"placeholder": "e.g. Council"}),
            "intro": forms.Textarea(attrs={"rows": 2}),
        }
        labels = {"title": "Title", "intro": "Intro (optional)"}

    def create(self) -> LeadershipTab:
        """Make the People tab, last in the order."""
        return LeadershipTab.objects.add_people_tab(self.cleaned_data["title"], self.cleaned_data["intro"])


class LeadershipRoleForm(LeadershipAutosaveForm):
    """One role line (a title and that role's contact email) on a card in the editor.

    A saved line posts each field to its own save URL. A line made by "+ Add a role" has no
    row yet: its first save posts the title to the card's add URL (:meth:`create_on`), and
    the id that comes back is what every later save of that line uses.
    """

    class Meta:
        model = LeadershipRole
        fields = ["title", "email"]
        widgets = {
            "title": forms.TextInput(attrs={"placeholder": "e.g. Member Liaison"}),
            "email": forms.EmailInput(attrs={"placeholder": "someone@pastlives.space"}),
        }
        labels = {"title": "Role title", "email": "Contact email"}

    def create_on(self, listing: LeadershipListing) -> LeadershipRole:
        """Add the typed line under the card's last one."""
        self.instance = listing.add_role(self.cleaned_data["title"], self.cleaned_data["email"])
        return self.instance

    def editor_row(self) -> dict[str, Any]:
        """The saved line with its own URLs, so a new line's next save updates it instead of adding another."""
        role = self.instance
        return {
            "id": role.pk,
            "title": role.title,
            "email": role.email,
            "save_url": reverse("hub_admin_leadership_role_save", args=[role.pk]),
            "delete_url": reverse("hub_admin_leadership_role_delete", args=[role.pk]),
        }


class LeadershipAddForm(forms.Form):
    """Add a Person on one Leadership Directory tab: a member not listed on it and their first line there.

    The picker offers :meth:`MemberQuerySet.leadership_candidates` for that tab, so a member
    already on it is refused at the form even from a forged POST; :meth:`save` lists them
    last on the tab, and their cards on other tabs are untouched. The prefix carries the
    tab, so every People tab's form can sit on the page at once.
    """

    member = forms.ModelChoiceField(queryset=Member.objects.none(), label="Member", empty_label="Choose a member")
    title = forms.CharField(
        max_length=120, label="Role title", widget=forms.TextInput(attrs={"placeholder": "e.g. Council Secretary"})
    )
    email = forms.EmailField(
        required=False,
        label="Contact email",
        widget=forms.EmailInput(attrs={"placeholder": "someone@pastlives.space"}),
    )

    def __init__(self, *args: Any, tab: LeadershipTab, **kwargs: Any) -> None:
        kwargs["prefix"] = f"add-{tab.pk}"
        super().__init__(*args, **kwargs)
        self.tab = tab
        cast(forms.ModelChoiceField, self.fields["member"]).queryset = Member.objects.leadership_candidates(tab)

    def save(self) -> LeadershipListing:
        """List the chosen member last on the tab with the typed line, or relist them (see ``list_member``)."""
        return self.tab.list_member(self.cleaned_data["member"], self.cleaned_data["title"], self.cleaned_data["email"])


class LeadershipBadgeForm(LeadershipAutosaveForm):
    """A badge's label and color in the editor's Badges section, each saved as it changes (#571).

    The label is required and the color must be a six digit hex code (the model's
    ``validate_hex_color``); a refused value answers 422 and the editor puts the field back.
    """

    class Meta:
        model = LeadershipBadge
        fields = ["label", "color"]
        widgets = {"label": forms.TextInput(attrs={"placeholder": "e.g. Elevator Certified"})}
        labels = {"label": "Badge label", "color": "Color"}


class LeadershipBadgeAddForm(forms.ModelForm):
    """The Add a Badge modal: a label and a color for a new badge, which nobody holds yet."""

    class Meta:
        model = LeadershipBadge
        fields = ["label", "color"]
        widgets = {
            "label": forms.TextInput(attrs={"placeholder": "e.g. Elevator Certified"}),
            "color": forms.TextInput(attrs={"type": "color"}),
        }
        labels = {"label": "Label", "color": "Color"}


class LocationForm(forms.ModelForm):
    """Add or edit a Location on the admin Locations page (#616).

    ``shares_space_with`` lists every other location, active or not, so a link to a deactivated
    one can still be seen and removed; the link is symmetric, so saving it here shows on the
    other location too. The guild picker offers active guilds plus the one already set. A new
    location starts active, so the Active switch shows only when editing.
    """

    class Meta:
        model = Location
        fields = ["name", "guild", "note", "shares_space_with", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. Hot Glass Room"}),
            "note": forms.TextInput(attrs={"placeholder": "e.g. Upstairs next to the Kitchen"}),
            "shares_space_with": forms.CheckboxSelectMultiple,
        }
        labels = {"shares_space_with": "Shares space with", "is_active": "Active"}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        guild_field = cast(forms.ModelChoiceField, self.fields["guild"])
        guild_field.queryset = Guild.objects.filter(Q(is_active=True) | Q(pk=self.instance.guild_id)).order_by("name")
        guild_field.empty_label = "No guild"
        guild_field.help_text = "The guild whose page shows when this area is in use. Optional."
        self.fields["name"].help_text = ""
        self.fields["note"].help_text = "A short note, shown here only. Optional."
        shares = cast(forms.ModelMultipleChoiceField, self.fields["shares_space_with"])
        shares.queryset = Location.objects.exclude(pk=self.instance.pk).order_by("name")
        shares.help_text = "Something in a linked location makes this one show as in use too, and the other way round."
        if self.instance.pk is None:
            del self.fields["is_active"]
        else:
            self.fields["is_active"].help_text = "Offer this location on forms. Turn off to retire it."


def badge_delete_message(holders: int) -> str:
    """The Delete badge confirm's body: how many people hold the badge, all of whose cards lose it at once."""
    if holders == 0:
        return "Nobody holds this badge, so only the badge goes."
    who = "1 person holds it" if holders == 1 else f"{holders} people hold it"
    return f"{who}. It comes off all of their cards at once."


@dataclass
class LeadershipBadgeToggle:
    """One badge's toggle on a person row in the editor: on when the row's member holds it."""

    badge: LeadershipBadge
    held: bool


@dataclass
class LeadershipEditorPerson:
    """One card on a People tab in the editor: the listing, a form per role line, and a toggle per badge."""

    listing: LeadershipListing
    role_forms: list[LeadershipRoleForm]
    badges: list[LeadershipBadgeToggle]


@dataclass
class LeadershipEditorBadge:
    """One badge in the editor's Badges section: its form and how many members hold it."""

    badge: LeadershipBadge
    form: LeadershipBadgeForm
    holders: int

    @property
    def delete_confirm_id(self) -> str:
        """The DOM id of this badge's Delete confirm modal."""
        return f"leadership-badge-delete-{self.badge.pk}"

    @property
    def delete_message(self) -> str:
        """The Delete confirm's body, naming how many people hold the badge."""
        return badge_delete_message(self.holders)


@dataclass
class LeadershipEditorPane:
    """One tab's pane in the editor: its title and intro, its people, and its Add a person form.

    Guild Leads has no people and no add form; its cards are read from each guild.
    ``hidden`` counts the people taken off the tab earlier, whose kept lines a delete takes
    too. ``open_add`` opens the Add a person modal on load, for a refused add or the member
    edit page's link.
    """

    tab: LeadershipTab
    form: LeadershipTabForm
    people: list[LeadershipEditorPerson]
    add_form: LeadershipAddForm | None
    hidden: int = 0
    open_add: bool = False

    @property
    def add_modal_id(self) -> str:
        """The DOM id of this tab's Add a person modal."""
        return f"leadership-add-{self.tab.pk}"

    @property
    def delete_confirm_id(self) -> str:
        """The DOM id of this tab's Delete tab confirm modal."""
        return f"leadership-delete-{self.tab.pk}"

    @property
    def delete_message(self) -> str:
        """The Delete tab confirm's body: who comes off the tab, whose kept lines go with it, and what stays.

        Counts the people on show, and apart from them the people taken off the tab earlier
        (``hidden``), whose lines were kept for adding them back and go with the tab too.
        """
        shown, hidden = len(self.people), self.hidden
        if not (shown or hidden):
            return "Nobody is on this tab, so only the tab goes."
        if shown == 0:
            lead = "Nobody is shown on this tab."
        elif shown == 1:
            lead = "1 person comes off it."
        else:
            lead = f"{shown} people come off it."
        kept = ""
        if hidden:
            who = "1 person" if hidden == 1 else f"{hidden} people"
            kept = f" The lines kept for {who} taken off it earlier go too."
        return f"{lead}{kept} Everyone's lines on other tabs stay."


class LeadershipEditor:
    """The Leadership Directory admin: the page wording, the badges, then one pane per tab in admin order.

    One query for the badges with their holder counts, four for the tabs, their listed
    cards, their role lines and their members' badges, one for the hidden card counts, then
    one picker query per People tab. ``requested`` is ``?tab=``.
    ``add_member`` is ``?add=<member id>``, the member edit page's link, which opens Add a person with that member chosen on the
    first People tab they are not on. ``add_form``, ``tab_add_form`` and ``badge_add_form``
    are refused bound forms to re-render with their errors and their modal open; a refused
    add opens its tab.
    """

    def __init__(
        self,
        *,
        requested: str | None = None,
        add_member: str | None = None,
        add_form: LeadershipAddForm | None = None,
        tab_add_form: LeadershipTabAddForm | None = None,
        badge_add_form: LeadershipBadgeAddForm | None = None,
    ) -> None:
        self.page_form = LeadershipPageForm(instance=LeadershipPage.load())
        self.tab_add_form = tab_add_form or LeadershipTabAddForm(prefix="newtab")
        self.badge_add_form = badge_add_form or LeadershipBadgeAddForm(prefix="newbadge")
        # The "+ Add a role" template; the script swaps __prefix__ for a fresh key per line.
        self.new_role_form = LeadershipRoleForm(prefix="role-__prefix__")
        self.badges = [
            LeadershipEditorBadge(
                badge=badge,
                form=LeadershipBadgeForm(instance=badge, prefix=f"badge-{badge.pk}"),
                holders=badge.holder_count,
            )
            for badge in LeadershipBadge.objects.with_holder_counts()
        ]
        tabs = list(LeadershipTab.objects.with_listed())
        hidden = LeadershipListing.objects.hidden_counts_by_tab()
        self.panes = [self._pane(tab, hidden[tab.pk]) for tab in tabs]
        target = self._add_target(add_form, add_member)
        self.open_tab = target.tab if target else LeadershipTab.pick(tabs, requested)

    def _toggles(self, listing: LeadershipListing) -> list[LeadershipBadgeToggle]:
        """A toggle per badge for the listing's member, on for each badge they hold (read from the prefetch)."""
        held = {badge.pk for badge in listing.member.leadership_badges.all()}
        return [LeadershipBadgeToggle(badge=entry.badge, held=entry.badge.pk in held) for entry in self.badges]

    def _pane(self, tab: LeadershipTab, hidden: int) -> LeadershipEditorPane:
        form = LeadershipTabForm(instance=tab, prefix=f"tab-{tab.pk}")
        if tab.is_guild_leads:
            return LeadershipEditorPane(tab=tab, form=form, people=[], add_form=None)
        people = [
            LeadershipEditorPerson(
                listing=listing,
                role_forms=[
                    LeadershipRoleForm(instance=role, prefix=f"role-{role.pk}") for role in listing.roles.all()
                ],
                badges=self._toggles(listing),
            )
            for listing in tab.listed_listings
        ]
        return LeadershipEditorPane(
            tab=tab, form=form, people=people, add_form=LeadershipAddForm(tab=tab), hidden=hidden
        )

    def _add_target(self, add_form: LeadershipAddForm | None, add_member: str | None) -> LeadershipEditorPane | None:
        """The pane whose Add a person opens on load, with the refused form or the linked member chosen."""
        people_panes = [pane for pane in self.panes if not pane.tab.is_guild_leads]
        if add_form is not None:
            target = next(pane for pane in people_panes if pane.tab.pk == add_form.tab.pk)
            target.add_form = add_form
        elif add_member is not None and add_member.isdecimal() and people_panes:
            member_id = int(add_member)
            target = next(
                (pane for pane in people_panes if member_id not in {p.listing.member_id for p in pane.people}),
                people_panes[0],
            )
            target.add_form = LeadershipAddForm(tab=target.tab, initial={"member": member_id})
        else:
            return None
        target.open_add = True
        return target


class MemberCapabilitiesForm(forms.Form):
    """A member's scoped, site-wide admin duties, one BooleanField per capability.

    Each field renders as a labeled toggle (``components/toggle.html``) on the member
    edit Permissions tab. A capability is the master switch: holding it usually both
    routes the matching approval/alert emails to this member AND lets them act on that
    object type, without granting full admin. Exceptions: Refunds and Can create events
    are action-only (they route nothing), Billing Administrator additionally gates the
    admin Payments dashboard, and Webmaster is alert-only (a failed automation alert, no
    action).
    These are SITE-WIDE — per-guild lead/staff authority is managed on the guild's own
    Staff tab, not here.

    Labels and help text come from :class:`membership.models.AdminCapability` (its
    ``Capability`` labels and ``DESCRIPTIONS`` map) so this page and the "View As"
    dropdown's self-service duty toggles always describe a duty the same way.

    Build for GET with ``MemberCapabilitiesForm(initial=MemberCapabilitiesForm.initial_for(member))``;
    on POST, ``form.selected()`` returns the checked capability values for
    :meth:`membership.models.Member.sync_admin_capabilities`.

    ``financials_locked`` (#1892) is for a viewer who may not change who holds Financials
    (:func:`membership.financials.may_change`): its toggle is disabled, so what they post for it is
    ignored and ``initial`` stands. The model refuses the change too.
    """

    cap_class_approver = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.CLASS_APPROVER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.CLASS_APPROVER],
    )
    cap_space_approver = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.SPACE_APPROVER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.SPACE_APPROVER],
    )
    cap_discount_approver = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.DISCOUNT_APPROVER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.DISCOUNT_APPROVER],
    )
    cap_events_approver = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.EVENTS_APPROVER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.EVENTS_APPROVER],
    )
    cap_billing_approver = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.BILLING_APPROVER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.BILLING_APPROVER],
    )
    cap_financials = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.FINANCIALS.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.FINANCIALS],
    )
    cap_refunds = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.REFUNDS.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.REFUNDS],
    )
    cap_equipment = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.EQUIPMENT.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.EQUIPMENT],
    )
    cap_space_manager = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.SPACE_MANAGER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.SPACE_MANAGER],
    )
    cap_reserve_locations = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.RESERVE_LOCATIONS.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.RESERVE_LOCATIONS],
    )
    cap_event_creator = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.EVENT_CREATOR.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.EVENT_CREATOR],
    )
    cap_webmaster = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.WEBMASTER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.WEBMASTER],
    )
    cap_tour_guide = forms.BooleanField(
        required=False,
        label=AdminCapability.LIMITED_TOUR_GUIDE_TITLE,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.TOUR_GUIDE],
    )
    cap_full_tour_guide = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.FULL_TOUR_GUIDE.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.FULL_TOUR_GUIDE],
    )
    cap_social_media_manager = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.SOCIAL_MEDIA_MANAGER],
    )
    cap_social_archive_viewer = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.SOCIAL_ARCHIVE_VIEWER.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.SOCIAL_ARCHIVE_VIEWER],
    )
    cap_council_secretary = forms.BooleanField(
        required=False,
        label=AdminCapability.Capability.COUNCIL_SECRETARY.label,
        help_text=AdminCapability.DESCRIPTIONS[AdminCapability.Capability.COUNCIL_SECRETARY],
    )

    # Field name → the capability it grants. The single source of truth both
    # ``initial_for`` and ``selected`` read, so the two never drift.
    _FIELD_TO_CAP: dict[str, str] = {
        "cap_class_approver": AdminCapability.Capability.CLASS_APPROVER,
        "cap_space_approver": AdminCapability.Capability.SPACE_APPROVER,
        "cap_discount_approver": AdminCapability.Capability.DISCOUNT_APPROVER,
        "cap_events_approver": AdminCapability.Capability.EVENTS_APPROVER,
        "cap_billing_approver": AdminCapability.Capability.BILLING_APPROVER,
        "cap_financials": AdminCapability.Capability.FINANCIALS,
        "cap_refunds": AdminCapability.Capability.REFUNDS,
        "cap_equipment": AdminCapability.Capability.EQUIPMENT,
        "cap_space_manager": AdminCapability.Capability.SPACE_MANAGER,
        "cap_reserve_locations": AdminCapability.Capability.RESERVE_LOCATIONS,
        "cap_event_creator": AdminCapability.Capability.EVENT_CREATOR,
        "cap_webmaster": AdminCapability.Capability.WEBMASTER,
        "cap_tour_guide": AdminCapability.Capability.TOUR_GUIDE,
        "cap_full_tour_guide": AdminCapability.Capability.FULL_TOUR_GUIDE,
        "cap_social_media_manager": AdminCapability.Capability.SOCIAL_MEDIA_MANAGER,
        "cap_social_archive_viewer": AdminCapability.Capability.SOCIAL_ARCHIVE_VIEWER,
        "cap_council_secretary": AdminCapability.Capability.COUNCIL_SECRETARY,
    }

    def __init__(self, *args: Any, financials_locked: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if financials_locked:
            field = self.fields["cap_financials"]
            field.disabled = True
            field.help_text = f"{field.help_text} {LOCKED_MESSAGE}"

    @classmethod
    def initial_for(cls, member: Member) -> dict[str, bool]:
        """The checked-state map for ``member``'s currently held capabilities."""
        held = set(member.admin_capabilities.values_list("capability", flat=True))
        return {name: cap in held for name, cap in cls._FIELD_TO_CAP.items()}

    def selected(self) -> list[str]:
        """The capability values whose toggles are checked (call after ``is_valid``)."""
        return [cap for name, cap in self._FIELD_TO_CAP.items() if self.cleaned_data.get(name)]


@dataclass
class MemberBadgeToggle:
    """One badge's toggle on the member Edit page: the badge, for its pill, and the field to render."""

    badge: LeadershipBadge
    field: forms.BoundField


class MemberBadgesForm(forms.Form):
    """The member Edit page's Badges toggles (#650): one per leadership badge, on when the member holds it.

    Never posted or validated. Each toggle gives or takes its badge at once through the
    Leadership editor's give and take endpoints, whose URLs ride on the checkbox for the
    page's script; the form exists so each one renders through ``components/toggle.html``.
    The ``badges`` prefix keeps the names clear of the Details form's fields, which the
    Leadership section sits inside.
    """

    prefix = "badges"

    def __init__(self, member: Member) -> None:
        super().__init__()
        held = set(member.leadership_badges.values_list("pk", flat=True))
        self._badges = list(LeadershipBadge.objects.order_by("id"))
        for badge in self._badges:
            self.fields[f"badge_{badge.pk}"] = forms.BooleanField(
                required=False,
                label=badge.label,
                initial=badge.pk in held,
                widget=forms.CheckboxInput(
                    attrs={
                        "data-member-badge-toggle": "",
                        "data-badge-label": badge.label,
                        "data-give-url": reverse("hub_admin_leadership_badge_give", args=[badge.pk, member.pk]),
                        "data-take-url": reverse("hub_admin_leadership_badge_take", args=[badge.pk, member.pk]),
                    }
                ),
            )

    def toggles(self) -> list[MemberBadgeToggle]:
        """Every badge in the order they were made, each with its bound toggle."""
        return [MemberBadgeToggle(badge=badge, field=self[f"badge_{badge.pk}"]) for badge in self._badges]


class _OwnFieldErrorsOnly(forms.ModelForm):
    """Keep only the model validation errors this form can show, for a form over part of a model.

    ``SiteConfiguration.clean`` checks the Member Agreement rule on every save, whichever page
    saves. On a form without ``member_agreement_url`` Django cannot attach that error to a field
    and raises "has no field named", a 500 on a page that cannot fix it anyway. The rule is about
    another page's fields, so this page drops the error and saves; the Member Agreement page,
    which has the field, still shows it (#922).

    A new ``clean`` rule spanning fields on two pages must key its error on the field the saving
    page owns, or raise it as a non-field error; an error keyed on another page's field is dropped.
    """

    def _update_errors(self, errors: forms.ValidationError) -> None:
        if hasattr(errors, "error_dict"):
            for name in [name for name in errors.error_dict if name != NON_FIELD_ERRORS and name not in self.fields]:
                del errors.error_dict[name]
            if not errors.error_dict:
                return
        super()._update_errors(errors)  # type: ignore[misc]  # private hook django-stubs omits


class SiteSettingsForm(_OwnFieldErrorsOnly):
    """Site Settings' slice of the SiteConfiguration singleton: Brand, General, Calendar and Discord.

    Calendar feed rows live on the separate ``CalendarFeedFormSet`` below — keeping
    them off this form lets the Calendar tab manage an arbitrary number of feeds
    via a Django inline-style formset.

    The Member Agreement, Manage Features, Manage CMS and Automations pages each own the rest
    (#922), on the forms after this one. A field belongs to exactly one of them, because a
    ModelForm writes every field it lists and a checkbox missing from a POST reads as off: a field
    on two pages' forms would be switched off by every save of the page that does not show it.
    """

    class Meta:
        model = SiteConfiguration
        fields = [
            "org_name",
            "org_short_name",
            "org_legal_name",
            "org_logo",
            "org_primary_color",
            "org_support_email",
            "org_website_url",
            "google_play_url",
            "app_store_url",
            "registration_mode",
            "former_member_signin_message",
            "guest_member_signin_message",
            "kiln_tickets_open",
            "reservation_approver_guild",
            "suspended_member_signin_message",
            "sync_classes_enabled",
            "classes_calendar_color",
            "mailchimp_api_key",
            "mailchimp_list_id",
            "google_analytics_measurement_id",
            "discord_general_webhook_url",
            "discord_leadership_webhook_url",
            "discord_officers_webhook_url",
            "discord_reservations_webhook_url",
            "discord_activity_webhook_url",
            "discord_server_id",
            "discord_member_role_id",
            "discord_leadership_role_id",
            "discord_guild_officers_role_id",
            "discord_guild_leads_role_id",
            "discord_tour_guides_role_id",
            "discord_instructors_role_id",
            "discord_role_message_channel_id",
            "discord_role_message_id",
            "discord_role_message_extra_ids",
            "member_event_policy",
            "member_google_calendar_id",
            "public_google_calendar_id",
            "google_calendar_sync_enabled",
            "discord_events_sync_enabled",
            "eventbrite_sync_enabled",
            "discord_calendar_channel_id",
            "discord_calendar_posts_enabled",
            "discord_classes_channel_id",
            "discord_classes_posts_enabled",
            "discord_info_channel_id",
            "discord_info_message_id",
            "discord_info_links_content",
            "discord_leadership_directory_channel_id",
        ]
        widgets = {
            "org_primary_color": forms.TextInput(attrs={"type": "color"}),
            "classes_calendar_color": forms.TextInput(attrs={"type": "color"}),
            "former_member_signin_message": forms.Textarea(attrs={"rows": 2}),
            "guest_member_signin_message": forms.Textarea(attrs={"rows": 2}),
            "suspended_member_signin_message": forms.Textarea(attrs={"rows": 2}),
            "member_google_calendar_id": forms.TextInput(attrs={"placeholder": "abc123@group.calendar.google.com"}),
            "public_google_calendar_id": forms.TextInput(attrs={"placeholder": "abc123@group.calendar.google.com"}),
            "discord_info_links_content": forms.Textarea(attrs={"rows": 14}),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # A guild hidden since it was picked stays choosable, or every later save of the page would be refused.
        approver = cast(forms.ModelChoiceField, self.fields["reservation_approver_guild"])
        approver.queryset = Guild.objects.filter(
            Q(is_active=True) | Q(pk=self.instance.reservation_approver_guild_id)
        ).order_by("name")
        approver.empty_label = "No guild (admins only)"

    def save(self, commit: bool = True) -> SiteConfiguration:
        """Write only this form's columns, as ``_SiteConfigurationSliceForm`` does.

        A whole row save would put back, from the copy this page loaded, columns other code
        writes meanwhile: the leadership directory sync's message ids, hash and date (#1149)
        and the other pages' settings.
        """
        instance = cast(SiteConfiguration, super().save(commit=False))
        if commit:
            instance.save(update_fields=list(self._meta.fields or ()))
        return instance

    def _clean_role_id(self, name: str) -> str:
        """A Discord role id is digits only; blank turns that role off."""
        value = str(self.cleaned_data.get(name) or "").strip()
        if value and not re.fullmatch(r"[0-9]+", value):
            raise forms.ValidationError("A Discord role id is numbers only. Leave it blank to turn this role off.")
        return value

    def clean_discord_leadership_role_id(self) -> str:
        return self._clean_role_id("discord_leadership_role_id")

    def clean_discord_guild_officers_role_id(self) -> str:
        return self._clean_role_id("discord_guild_officers_role_id")

    def clean_discord_guild_leads_role_id(self) -> str:
        return self._clean_role_id("discord_guild_leads_role_id")

    def clean_discord_tour_guides_role_id(self) -> str:
        return self._clean_role_id("discord_tour_guides_role_id")

    def clean_discord_instructors_role_id(self) -> str:
        return self._clean_role_id("discord_instructors_role_id")

    def clean_discord_leadership_directory_channel_id(self) -> str:
        """A Discord channel id is digits only; blank turns the leadership directory post off (#1149)."""
        value = str(self.cleaned_data.get("discord_leadership_directory_channel_id") or "").strip()
        if value and not re.fullmatch(r"[0-9]+", value):
            raise forms.ValidationError("A Discord channel id is numbers only. Leave it blank to turn the post off.")
        return value

    def check_discord_role_ids(self, role_formset: forms.BaseModelFormSet[Guild, GuildRoleForm] | None) -> bool:
        """Refuse managed Discord role ids that clash (#1148, #1270); call after this form and ``role_formset`` are valid.

        The page is one form, so every save posts every site field, the Discord ids included,
        whichever tab is showing: the managed ids are judged against the guilds' member role ids
        as stored or, when ``role_formset`` (the Discord tab's guild rows, bound only when that
        tab submitted) is given, as posted
        (:func:`core.events.discord_leadership_roles.role_id_conflicts` has the rules). Each
        error goes on its field.

        Returns:
            Whether the ids are fine.
        """
        from core.events.discord_leadership_roles import MANAGED_ROLES, role_id_conflicts

        posted = {
            row.instance.pk: row.cleaned_data["discord_role_ids"] for row in role_formset or [] if row.instance.pk
        }
        guild_member_role_ids = [
            role_id
            for pk, stored in Guild.all_objects.values_list("pk", "discord_role_ids")
            for role_id in (posted[pk] if pk in posted else stored or [])
        ]
        errors = role_id_conflicts(
            member_role_id=self.cleaned_data["discord_member_role_id"],
            role_ids={field_name: self.cleaned_data[field_name] for field_name, _ in MANAGED_ROLES},
            guild_member_role_ids=guild_member_role_ids,
        )
        for field_name, message in errors.items():
            self.add_error(field_name, message)
        return not errors

    def clean_discord_role_message_extra_ids(self) -> str:
        """Accept Discord message ids (digits only) and store them comma separated."""
        ids = split_discord_ids(self.cleaned_data["discord_role_message_extra_ids"])
        bad = [part for part in ids if not part.isdigit()]
        if bad:
            raise forms.ValidationError(f"Not a Discord message id: {', '.join(bad)}. Ids are numbers only.")
        return ", ".join(ids)

    def clean_discord_info_links_content(self) -> str:
        """Cap the links copy at Discord's embed-description limit before it can 400 a sync."""
        from hub.discord_info_post import EMBED_DESCRIPTION_MAX

        content: str = self.cleaned_data["discord_info_links_content"]
        if len(content) > EMBED_DESCRIPTION_MAX:
            raise forms.ValidationError(
                f"Keep the links content under {EMBED_DESCRIPTION_MAX:,} characters (Discord's embed limit)."
            )
        return content


class _SiteConfigurationSliceForm(_OwnFieldErrorsOnly):
    """One page's own columns of the SiteConfiguration singleton, written alone (#922).

    Three pages now save the same row. A whole row save would put back, from the copy this page
    loaded, a setting another admin changed on another page in the meantime; writing only this
    form's fields cannot (``SiteConfiguration.set_door_code`` does the same).
    """

    def save(self, commit: bool = True) -> SiteConfiguration:
        instance = cast(SiteConfiguration, super().save(commit=False))
        if commit:
            instance.save(update_fields=list(self._meta.fields or ()))
        return instance


class MemberAgreementSettingsForm(_SiteConfigurationSliceForm):
    """The Member Agreement page (#922): whether members must accept it, where it lives, and its edition."""

    class Meta:
        model = SiteConfiguration
        fields = ["member_agreement_required", "member_agreement_url", "member_agreement_version"]

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        if cleaned.get("member_agreement_required") and not cleaned.get("member_agreement_url"):
            self.add_error("member_agreement_url", "A URL is required if the agreement is enabled.")
        return cleaned


class ManageFeaturesForm(_SiteConfigurationSliceForm):
    """Manage Features' switches that stay flat booleans (#922), beside the ``FeatureSwitchFormSet`` cards.

    They gate a page or a behaviour rather than a whole feature family, so they are fields on the
    singleton and not registry features.
    """

    class Meta:
        model = SiteConfiguration
        fields = [
            "late_cancel_fees_enabled",
            "late_cancel_notice_hours",
            "late_cancel_grace_hours",
            "class_registration_enabled",
            "class_registration_disabled_note",
            "multi_seat_registration_enabled",
            "help_page_enabled",
            "guided_tours_enabled",
            "guild_welcome_email_enabled",
            "display_demo_classes",
            "display_demo_guild",
            "member_directory_public",
        ]
        widgets = {"class_registration_disabled_note": forms.Textarea(attrs={"rows": 3})}

    def clean(self) -> dict[str, Any]:
        """The notice members are told must be at least an hour, and the hidden grace shorter than it.

        A grace equal to the notice would make every cancel free while the copy promises a fee.
        """
        cleaned = cast(dict[str, Any], super().clean())
        notice = cleaned.get("late_cancel_notice_hours")
        grace = cleaned.get("late_cancel_grace_hours")
        if notice is not None and notice < 1:
            self.add_error("late_cancel_notice_hours", "Give members at least 1 hour of notice.")
        elif notice is not None and grace is not None and grace >= notice:
            self.add_error("late_cancel_grace_hours", "The grace period must be shorter than the notice.")
        return cleaned


class ManageCmsForm(_SiteConfigurationSliceForm):
    """Manage CMS's own settings (#922): the instructor discount code switches and the personal code percent (#1065)."""

    class Meta:
        model = SiteConfiguration
        fields = [
            "instructor_discount_codes_enabled",
            "instructor_code_discount_pct",
        ]


class CalendarFeedForm(forms.ModelForm):
    """One row in the Calendar tab's feeds list."""

    class Meta:
        model = CalendarFeed
        fields = ["name", "ical_url", "color"]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. Classes"}),
            "ical_url": forms.URLInput(attrs={"placeholder": "https://calendar.google.com/calendar/ical/..."}),
            "color": forms.TextInput(attrs={"type": "color"}),
        }


CalendarFeedFormSet = forms.modelformset_factory(
    CalendarFeed,
    form=CalendarFeedForm,
    extra=0,
    can_delete=True,
)


# The Automations page (#922). One row per scheduled job, saved by the page's Save: its
# ``enabled`` toggle and its frequency (#1427). The row set is fixed by the code registry (not
# user-managed), so ``extra=0`` and no add/delete — admins pause or run jobs, they don't add or remove them.
class ScheduledJobStateForm(forms.ModelForm):
    """One job's controls on Automations: on or off, and how often it runs.

    An always on job (``toggleable=False``) has no ``enabled`` field, so saving its frequency can
    never pause it. A job with its own cron (``EXTERNAL``) has no frequency field."""

    class Meta:
        model = ScheduledJobState
        fields = ["enabled", "cadence"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from core.scheduled_jobs import JOBS_BY_KEY, Cadence

        super().__init__(*args, **kwargs)
        job = JOBS_BY_KEY.get(self.instance.task_key)
        if job is not None and not job.toggleable:
            del self.fields["enabled"]
        if job is None or not job.cadence_choices:
            del self.fields["cadence"]
            return
        labels = dict(Cadence.choices)
        self.fields["cadence"] = forms.ChoiceField(
            label="Frequency",
            choices=[(value, labels[value]) for value in job.cadence_choices],
            # Required: a POST that leaves the frequency out is refused, never read as a reset to the default.
            initial=job.cadence_from({job.key: self.instance.cadence}),
        )
        if not self.is_bound:
            self.initial["cadence"] = job.cadence_from({job.key: self.instance.cadence})

    def clean_cadence(self) -> str:
        """The pick, saved blank when it is the job's own frequency, so the row keeps meaning "its own schedule"."""
        from core.scheduled_jobs import JOBS_BY_KEY

        pick = cast(str, self.cleaned_data["cadence"])
        return "" if pick == JOBS_BY_KEY[self.instance.task_key].cadence else pick


ScheduledJobStateFormSet: type[forms.BaseModelFormSet] = forms.modelformset_factory(
    ScheduledJobState,
    form=ScheduledJobStateForm,
    extra=0,
)


class FeatureSwitchForm(forms.ModelForm):
    """One feature's card on Manage Features (#922): its state and its Coming soon message.

    The message input is always rendered and always saved — it only *means* anything in the
    Coming soon state, and keeping the typed text through a trip to Hidden and back is kinder
    than clearing copy an admin wrote.
    """

    class Meta:
        model = FeatureSwitch
        fields = ["state", "message"]
        widgets = {
            # x-model: the card shows its chosen people while Admins and chosen people is picked (#1815).
            "state": forms.RadioSelect(attrs={"x-model": "state"}),
            "message": forms.TextInput(attrs={"placeholder": DEFAULT_SOON_MESSAGE, "maxlength": 200}),
        }


# Manage Features (#922). One card per registry feature, saved by the page's Save. The row set
# is fixed by ``core.features.FEATURES`` (not user-managed), so ``extra=0`` and no add/delete —
# admins change a feature's state, they don't add or remove features.
FeatureSwitchFormSet: type[forms.BaseModelFormSet] = forms.modelformset_factory(
    FeatureSwitch,
    form=FeatureSwitchForm,
    extra=0,
)


class FeatureAccessAddForm(forms.Form):
    """Add a member to one feature's chosen people on Manage Features (#1815).

    The house member picker (``inquiryMemberPicker``): a search box over the active members not
    already chosen, whose picked label is what posts. Each card has its own, so the form is
    prefixed with the feature key and its box belongs to the card's own ``<form>`` by id, since the
    card sits inside the page's Save form.
    """

    def __init__(self, *args: Any, feature_key: str, labels: dict[str, Member], **kwargs: Any) -> None:
        from hub.cubby_forms import member_picker_field

        kwargs["prefix"] = f"people-{feature_key}"
        super().__init__(*args, **kwargs)
        self.feature_key = feature_key
        self.form_id = f"feature-add-{feature_key}"
        self.MEMBER_LIST_ID = f"feature-people-{feature_key}"
        field = member_picker_field(self.MEMBER_LIST_ID)
        field.label = "Add a Member"
        field.widget.attrs["form"] = self.form_id
        self.fields["member"] = field
        self.member_options = [(label, f"Member #{member.pk}") for label, member in labels.items()]
        self._members_by_label = member_picker_lookup(labels)

    def clean_member(self) -> Member:
        picked = self._members_by_label.get(member_picker_key(self.cleaned_data["member"]))
        if picked is None:
            raise forms.ValidationError("Pick a member from the list.")
        return picked


class DiscordGuildEmojiForm(forms.ModelForm):
    """One row in the Site Settings → Discord tab's emoji → guild map (D2)."""

    class Meta:
        model = DiscordGuildEmoji
        fields = ["emoji", "guild"]
        widgets = {
            "emoji": forms.TextInput(attrs={"placeholder": "🔥 or name:id"}),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Only active guilds are pickable (the map drives live joins).
        guild_field = cast(forms.ModelChoiceField, self.fields["guild"])
        guild_field.queryset = Guild.objects.filter(is_active=True).order_by("name")


DiscordGuildEmojiFormSet = forms.modelformset_factory(
    DiscordGuildEmoji,
    form=DiscordGuildEmojiForm,
    extra=0,
    can_delete=True,
)


class GuildRoleForm(forms.ModelForm):
    """One active guild's canonical outbound Discord role id(s) (D3).

    The model field is a JSON list (Glass keeps two roles in lockstep); this form
    presents it as a single space/comma-separated text input and parses it back.
    """

    discord_role_ids = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 123456789012345678"}),
        help_text=(
            "Discord role id(s) assigned/removed when a member joins/leaves in-app. Separate "
            "multiple with commas or spaces (most guilds have one; a collapsed guild like Glass has "
            "two). Blank disables outbound role sync for this guild."
        ),
    )

    class Meta:
        model = Guild
        # ``discord_role_ids`` is handled as a declared field below. Per guild lead roles are no
        # longer managed (#1270), so ``discord_lead_role_id`` is not on the page.
        fields: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields["discord_role_ids"].initial = " ".join(self.instance.discord_role_ids or [])

    def clean_discord_role_ids(self) -> list[str]:
        raw = self.cleaned_data.get("discord_role_ids", "") or ""
        ids = [token for token in re.split(r"[,\s]+", raw.strip()) if token]
        for token in ids:
            if not re.fullmatch(r"[0-9]+", token):
                raise forms.ValidationError(f"'{token}' is not a valid Discord role id (digits only).")
        return ids

    def save(self, commit: bool = True) -> Guild:
        self.instance.discord_role_ids = self.cleaned_data["discord_role_ids"]
        return cast(Guild, super().save(commit=commit))


GuildRoleFormSet = forms.modelformset_factory(
    Guild,
    form=GuildRoleForm,
    extra=0,
    can_delete=False,
)


class SlideshowSettingsForm(forms.ModelForm):
    """The Slideshow page's own slice of SiteConfiguration: timing + which blocks self-build.

    These fields left ``SiteSettingsForm`` when the Slideshow admin became its own page; they
    are not duplicated across the two forms.
    """

    class Meta:
        model = SiteConfiguration
        fields = [
            "signage_default_slide_seconds",
            "signage_event_days_ahead",
            "signage_show_events",
            "signage_show_classes",
            "signage_show_guilds",
            "signage_show_calendar",
            "signage_show_voting",
            "signage_show_directory",
            "signage_show_teach",
            "signage_show_tour",
            "signage_tour_url",
        ]


class SlideshowZoneForm(forms.ModelForm):
    """One row in the Slideshow page's Screens editor — one physical screen location."""

    class Meta:
        model = SlideshowZone
        fields = ["name", "slug", "is_enabled", "sort_order"]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. Woodshop"}),
            "slug": forms.TextInput(attrs={"placeholder": "woodshop"}),
        }
        help_texts = {
            "slug": "Used in the screen URL: slideshow.pastlives.space/<slug>/. Leave blank to auto-fill from the name.",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The slug auto-fills from the name (below) when left blank, so it isn't required.
        self.fields["slug"].required = False

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        if cleaned.get("DELETE"):
            return cleaned
        if cleaned.get("name") and not cleaned.get("slug"):
            cleaned["slug"] = slugify(cleaned["name"])
        return cleaned


SlideshowZoneFormSet = forms.modelformset_factory(
    SlideshowZone,
    form=SlideshowZoneForm,
    extra=0,
    can_delete=True,
)


class SlideshowSlideForm(forms.ModelForm):
    """One row in the Slideshow page's Slides editor.

    A row is a custom slide OR a mirror of a published guild announcement — the ``kind``
    select toggles which fields apply (Alpine ``x-model`` in the template). Because only
    an admin reaches this page, the announcement picker is the privacy-safe, admin-curated
    opt-in the design requires.
    """

    announcement = forms.ModelChoiceField(
        queryset=GuildAnnouncement.objects.published(),
        required=False,
        empty_label="— choose an announcement —",
        help_text="Pick a published announcement to mirror. Only used for 'Guild announcement' slides.",
    )
    # Themed "Remove image" button drives this hidden flag (Django's raw Clear checkbox
    # is suppressed by using a plain FileInput widget). See save().
    remove_image = forms.BooleanField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = SlideshowSlide
        fields = [
            "kind",
            "zone",
            "title",
            "body",
            "image",
            "link_url",
            "show_qr",
            "announcement",
            "starts_on",
            "ends_on",
            "is_enabled",
            "sort_order",
        ]
        widgets = {
            "kind": forms.Select(attrs={"x-model": "kind"}),
            "body": forms.Textarea(attrs={"rows": 3}),
            "image": forms.FileInput(),
            # Drag-to-reorder (grip handle / move buttons) rewrites this hidden value to the
            # row's visual index; "Save slides" persists it. Never a visible number input.
            "sort_order": forms.HiddenInput(),
            "starts_on": forms.DateInput(
                attrs={"type": "date", "@click": "try { $event.currentTarget.showPicker() } catch (e) {}"}
            ),
            "ends_on": forms.DateInput(
                attrs={"type": "date", "@click": "try { $event.currentTarget.showPicker() } catch (e) {}"}
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["zone"].empty_label = "All screens"  # type: ignore[attr-defined]

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        if cleaned.get("DELETE"):
            return cleaned
        has_saved_image = bool(self.instance.pk and self.instance.image)
        has_content = bool(
            cleaned.get("title")
            or cleaned.get("body")
            or cleaned.get("image")
            or cleaned.get("link_url")
            or cleaned.get("announcement")
            or has_saved_image
        )
        if not has_content:
            # An untouched +Add row — don't block the save with a requirement error.
            return cleaned
        if cleaned.get("kind") == SlideshowSlide.Kind.ANNOUNCEMENT:
            if not cleaned.get("announcement"):
                raise forms.ValidationError("Pick an announcement for this slide.")
        elif not cleaned.get("title") and not cleaned.get("image") and not has_saved_image:
            raise forms.ValidationError("Give the slide a title or an image.")
        return cleaned

    def save(self, commit: bool = True) -> SlideshowSlide:
        instance = cast(SlideshowSlide, super().save(commit=False))
        # Honor the "Remove image" button unless a new file was uploaded in the same submit.
        # A plain FileInput keeps the existing file in cleaned_data, so detect a genuine new
        # upload via request.FILES rather than the (kept-or-new) cleaned value.
        new_upload = self.add_prefix("image") in self.files
        if self.cleaned_data.get("remove_image") and not new_upload:
            instance.image = None
        if commit:
            instance.save()
        return instance


SlideshowSlideFormSet = forms.modelformset_factory(
    SlideshowSlide,
    form=SlideshowSlideForm,
    extra=0,
    can_delete=True,
)


class VotePreferenceForm(forms.Form):
    """Form for submitting or updating a member's persistent guild vote preferences."""

    guild_1st = forms.ModelChoiceField(
        queryset=Guild.objects.filter(is_active=True),
        label="1st Choice (5 pts)",
        empty_label="-- Select a guild --",
    )
    guild_2nd = forms.ModelChoiceField(
        queryset=Guild.objects.filter(is_active=True),
        label="2nd Choice (3 pts)",
        empty_label="-- Select a guild --",
    )
    guild_3rd = forms.ModelChoiceField(
        queryset=Guild.objects.filter(is_active=True),
        label="3rd Choice (2 pts)",
        empty_label="-- Select a guild --",
    )

    def clean(self) -> dict:
        """Validate the ranked ballot.

        All three choices are required (policy: every ballot assigns 5, 3, and 2
        points), and they must be distinct guilds.
        """
        cleaned: dict = super().clean() or {}
        g1 = cleaned.get("guild_1st")
        g2 = cleaned.get("guild_2nd")
        g3 = cleaned.get("guild_3rd")

        # A guild picked twice: mark each later pick with the choice it repeats, and say which guild
        # and which choices in the form's one message.
        ranks = {"guild_1st": "1st", "guild_2nd": "2nd", "guild_3rd": "3rd"}
        first_rank: dict[int, str] = {}
        clashes: dict[int, list[str]] = {}
        names: dict[int, str] = {}
        for field, guild in (("guild_1st", g1), ("guild_2nd", g2), ("guild_3rd", g3)):
            if guild is None:
                continue
            if guild.pk in first_rank:
                clashes.setdefault(guild.pk, [first_rank[guild.pk]]).append(ranks[field])
                self.add_error(field, f"Already your {first_rank[guild.pk]} choice.")
            else:
                first_rank[guild.pk] = ranks[field]
                names[guild.pk] = guild.name
        if clashes:
            # Three choices hold at most one guild picked more than once.
            pk, picked = next(iter(clashes.items()))
            raise forms.ValidationError(
                f"{names[pk]} is picked for your {_choice_list(picked)} choices. Each choice must be a different guild."
            )

        return cleaned


def _choice_list(ranks: list[str]) -> str:
    """ "1st and 2nd", or "1st, 2nd and 3rd"."""
    return ranks[0] if len(ranks) == 1 else f"{', '.join(ranks[:-1])} and {ranks[-1]}"


class GuildFAQItemForm(forms.ModelForm):
    """A single FAQ question/answer row on the guild edit page.

    Beyond the text answer, a row may add a video link and at most one document
    (an uploaded file OR a link). The XOR guard mirrors ``GuildMeetingNoteAttachmentForm``.
    """

    class Meta:
        model = GuildFAQItem
        fields = ["question", "answer", "video_url", "document", "document_url", "sort_order"]
        widgets = {
            "answer": forms.Textarea(attrs={"rows": 3}),
            "video_url": forms.URLInput(attrs={"placeholder": "https://www.youtube.com/watch?v=…"}),
            "document_url": forms.URLInput(attrs={"placeholder": "https://docs.google.com/…"}),
            "sort_order": forms.HiddenInput(),
        }
        labels = {
            "video_url": "Video link",
            "document": "Document (upload)",
            "document_url": "…or document link",
        }
        help_texts = {
            "answer": "You can use Markdown — **bold**, lists, and [links](https://example.com) all render on the page.",
        }

    def clean_video_url(self) -> str:
        """Accept only a link one of the video providers recognises (or blank)."""
        from classes.video_providers import validate_video_url

        return validate_video_url(self.cleaned_data.get("video_url"))

    def clean_answer(self) -> str:
        """The Markdown answer, refused when over the rich text size limit."""
        return limit_rich_text(self.cleaned_data.get("answer") or "")

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        # Rows flagged for deletion skip the check — mirrors the meeting-note form.
        if cleaned.get("DELETE"):
            return cleaned
        if cleaned.get("document") and cleaned.get("document_url"):
            raise forms.ValidationError("Add a document OR a link for this answer, not both.")
        return cleaned


GuildFAQItemFormSet = forms.inlineformset_factory(Guild, GuildFAQItem, form=GuildFAQItemForm, extra=0, can_delete=True)


class GuildLinkForm(forms.ModelForm):
    """A single external-link row on the guild edit page."""

    class Meta:
        model = GuildLink
        fields = ["label", "url", "sort_order"]
        widgets = {"sort_order": forms.HiddenInput()}


GuildLinkFormSet = forms.inlineformset_factory(Guild, GuildLink, form=GuildLinkForm, extra=0, can_delete=True)


class GuildMailingListEmailForm(forms.ModelForm):
    """A single mailing-list row on the guild edit page: a plain address, or a saved member (#729).

    A saved member's row is listed by name; its address is theirs, so it is not edited here (the
    field is disabled and keeps the saved value). Deleting the row removes them from the list.
    An address that unsubscribed (#1763) is shown tagged and read only, and can't be typed back in.
    """

    class Meta:
        model = GuildMailingListEmail
        fields = ["email", "label", "sort_order"]
        widgets = {"sort_order": forms.HiddenInput()}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.user_id is not None or (self.instance.pk is not None and self.instance.is_unsubscribed):
            self.fields["email"].disabled = True

    def clean_email(self) -> str:
        """Refuse an address that unsubscribed from this guild's list (#1763), unless the row already holds it."""
        from membership.models import GuildMailingListOptOut

        email: str = self.cleaned_data["email"]
        address = (email or "").strip().lower()
        unchanged = self.instance.pk is not None and (self.instance.email or "").strip().lower() == address
        if (
            not unchanged
            and GuildMailingListOptOut.objects.filter(guild_id=self.instance.guild_id, email=address).exists()
        ):
            raise forms.ValidationError(f"{address} unsubscribed from this mailing list and can't be added back.")
        return email


GuildMailingListFormSet = forms.inlineformset_factory(
    Guild, GuildMailingListEmail, form=GuildMailingListEmailForm, extra=0, can_delete=True
)


class OrgInfoPageForm(forms.ModelForm):
    """Main edit form for the Space & Org Info page — rich-text sections + the two images.

    The text blocks are dual-mode fields: legacy values are Markdown, but the editor is a
    Quill rich-text editor (``PageContentEditorWidget``) and every save goes through
    ``sanitize_page_submission`` — editor HTML is sanitized to the page-content allowlist,
    a non-HTML value (no-JS fallback) passes through and keeps rendering as Markdown. The
    FAQ and Links save via their own endpoints, exactly like the guild editor.
    """

    class Meta:
        model = OrgInfoPage
        fields = [
            "intro",
            "floorplan_caption",
            "parking",
            "who_to_contact",
            "code_of_conduct",
            "code_of_conduct_url",
            "banner_image",
            "floorplan_image",
        ]
        widgets = {
            "intro": PageContentEditorWidget(attrs={"rows": 4}),
            "floorplan_caption": forms.TextInput(
                attrs={"placeholder": "Guild locations, restrooms, and emergency exits."}
            ),
            "parking": PageContentEditorWidget(attrs={"rows": 4}),
            "who_to_contact": PageContentEditorWidget(attrs={"rows": 6}),
            "code_of_conduct": PageContentEditorWidget(attrs={"rows": 8}),
            "code_of_conduct_url": forms.URLInput(attrs={"placeholder": "https://docs.google.com/…"}),
        }
        labels = {
            "intro": "Intro / welcome",
            "floorplan_caption": "Map caption",
            "parking": "Parking & arrival",
            "who_to_contact": "Who's who / who to contact",
            "code_of_conduct": "Code of conduct",
            "code_of_conduct_url": "…or a code-of-conduct link",
            "banner_image": "Banner image",
            "floorplan_image": "Floor plan / map",
        }
        help_texts = {
            "intro": "Use the toolbar to format — bold, lists, and links.",
            "parking": "Use the toolbar to format.",
            "who_to_contact": "Use the toolbar to format — a list of 'topic → who to contact' works well.",
            "code_of_conduct": "Use the toolbar to format. Leave blank to link out with the field below instead.",
            "code_of_conduct_url": "Used only when the body above is blank.",
        }

    def clean_intro(self) -> str:
        return sanitize_page_submission(self.cleaned_data.get("intro") or "")

    def clean_parking(self) -> str:
        return sanitize_page_submission(self.cleaned_data.get("parking") or "")

    def clean_who_to_contact(self) -> str:
        return sanitize_page_submission(self.cleaned_data.get("who_to_contact") or "")

    def clean_code_of_conduct(self) -> str:
        return sanitize_page_submission(self.cleaned_data.get("code_of_conduct") or "")


class _RemovableRowForm(forms.ModelForm):
    """One row of a Help editor list: "+ Add" clones it from the empty form, Remove takes it off again."""

    def has_changed(self) -> bool:
        """A row added with "+ Add" and removed again before Save never changed anything.

        Remove drops the row from the page but TOTAL_FORMS still counts it, so Django builds
        the form with no posted keys at all. Its hidden ``sort_order`` then reads as changed
        (initial 0, nothing posted), as does a default the row shows (a category's audience,
        an article's published switch), which turns the missing row into required errors the
        admin cannot dismiss. A new row that posted none of the fields it shows is that row.
        A saved row always gets Django's answer, so one blanked out still errors.
        """
        if self.instance._state.adding and not any(
            self.data.get(field.html_name) or self.files.get(field.html_name) for field in self.visible_fields()
        ):
            return False
        return super().has_changed()


class OrgFAQItemForm(_RemovableRowForm):
    """A single FAQ question/answer row on the Space & Org Info editor — mirrors ``GuildFAQItemForm``.

    The answer is a dual-mode rich-text field (see ``OrgInfoPageForm``); the guild FAQ
    form stays plain Markdown — only the admin help-center editor moved to rich text.
    """

    class Meta:
        model = OrgFAQItem
        fields = ["question", "answer", "video_url", "document", "document_url", "sort_order"]
        widgets = {
            # Org FAQ answers historically rendered through the *member* Markdown profile —
            # the widget's markdown_profile keeps a legacy answer displaying identically.
            "answer": PageContentEditorWidget(attrs={"rows": 3}, markdown_profile="member"),
            "video_url": forms.URLInput(attrs={"placeholder": "https://www.youtube.com/watch?v=…"}),
            "document_url": forms.URLInput(attrs={"placeholder": "https://docs.google.com/…"}),
            "sort_order": forms.HiddenInput(),
        }
        labels = {
            "video_url": "Video link",
            "document": "Document (upload)",
            "document_url": "…or document link",
        }
        help_texts = {
            "answer": "Use the toolbar to format — bold, lists, and links all render on the page.",
        }

    def clean_answer(self) -> str:
        """Sanitize a rich-editor answer; reject one that sanitizes to nothing (e.g. ``<p><br></p>``)."""
        answer = sanitize_page_submission(self.cleaned_data["answer"])
        if not answer:
            raise forms.ValidationError("Add an answer.")
        return answer

    def clean_video_url(self) -> str:
        """Accept only a link one of the video providers recognises (or blank)."""
        from classes.video_providers import validate_video_url

        return validate_video_url(self.cleaned_data.get("video_url"))

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        if cleaned.get("DELETE"):
            return cleaned
        if cleaned.get("document") and cleaned.get("document_url"):
            raise forms.ValidationError("Add a document OR a link for this answer, not both.")
        return cleaned


OrgFAQItemFormSet = forms.inlineformset_factory(OrgInfoPage, OrgFAQItem, form=OrgFAQItemForm, extra=0, can_delete=True)


class OrgLinkForm(_RemovableRowForm):
    """A single external-link row on the Space & Org Info editor — mirrors ``GuildLinkForm``."""

    class Meta:
        model = OrgLink
        fields = ["label", "url", "sort_order"]
        widgets = {"sort_order": forms.HiddenInput()}


OrgLinkFormSet = forms.inlineformset_factory(OrgInfoPage, OrgLink, form=OrgLinkForm, extra=0, can_delete=True)


RESERVED_HELP_SLUGS = frozenset({"edit", "search", "categories", "articles", "faq", "links", "floorplan", "more"})
"""Slugs that collide with the fixed /help/… routes — a category can never claim one."""


class HelpCategoryForm(_RemovableRowForm):
    """A single help-center category row in the editor — mirrors ``OrgFAQItemForm``."""

    class Meta:
        model = HelpCategory
        fields = ["name", "slug", "audience", "description", "sort_order"]
        widgets = {"sort_order": forms.HiddenInput()}
        help_texts = {
            "slug": "Optional — the /help/ URL segment; auto-filled from the name.",
        }

    def clean_slug(self) -> str:
        """Reject slugs that collide with the fixed /help/… routes."""
        slug = cast(str, self.cleaned_data["slug"])
        if slug in RESERVED_HELP_SLUGS:
            raise forms.ValidationError("That name is reserved — pick another.")
        return slug


HelpCategoryFormSet = forms.modelformset_factory(HelpCategory, form=HelpCategoryForm, extra=0, can_delete=True)


class WikiArticleForm(_RemovableRowForm):
    """A single Wiki article row in the editor — mirrors ``OrgFAQItemForm``."""

    category = forms.ModelChoiceField(
        queryset=HelpCategory.objects.all(),
        required=False,
        empty_label="— No category (hidden from the landing grid) —",
    )
    related_articles = forms.ModelMultipleChoiceField(
        queryset=WikiArticle.objects.all(),
        required=False,
        widget=forms.SelectMultiple(attrs={"size": 6}),
        help_text=(
            "Ctrl/Cmd-click to pick a few — shown under 'Related guides'. "
            "Same-category guides fill the rest automatically."
        ),
    )

    class Meta:
        model = WikiArticle
        fields = ["title", "slug", "category", "body", "related_articles", "sort_order", "is_published"]
        widgets = {
            "sort_order": forms.HiddenInput(),
            "body": PageContentEditorWidget(attrs={"rows": 10}),
        }
        help_texts = {
            "slug": "Optional. The #anchor for deep links (e.g. /help/#guild-voting). Leave blank to fill it from the title.",
            "body": (
                "Use the toolbar to format — bold, headings, lists, and links all render on the page. "
                "A guide originally written in Markdown opens here as formatted text and saves as rich "
                "text from then on."
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """An article can't relate to itself — drop the row being edited from the picker."""
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["related_articles"].queryset = WikiArticle.objects.exclude(  # type: ignore[attr-defined]
                pk=self.instance.pk
            )

    def clean_body(self) -> str:
        """Sanitize a rich-editor body; reject one that sanitizes to nothing (e.g. ``<p><br></p>``)."""
        body = sanitize_page_submission(self.cleaned_data["body"])
        if not body:
            raise forms.ValidationError("The guide needs a body.")
        return body


WikiArticleFormSet = forms.inlineformset_factory(
    OrgInfoPage, WikiArticle, form=WikiArticleForm, extra=0, can_delete=True
)


class GuildMeetingNoteForm(forms.ModelForm):
    """The note's own fields (date, title, Markdown body). ``guild``/``created_by`` set in the view."""

    class Meta:
        model = GuildMeetingNote
        fields = ["meeting_date", "title", "body"]
        widgets = {
            "meeting_date": forms.DateInput(attrs={"type": "date"}),
            "body": forms.Textarea(attrs={"rows": 6}),
        }

    def clean_body(self) -> str:
        """The Markdown body, refused when over the rich text size limit."""
        return limit_rich_text(self.cleaned_data["body"])


class CouncilReminderForm(forms.ModelForm):
    """Add or edit one Council Meeting reminder on the Council Reminders page (#1737): how, how many days before, when.

    A second reminder with the same channel, days and time is refused by the model's unique constraint.
    """

    class Meta:
        model = CouncilReminder
        fields = ["channel", "days_before", "send_time"]
        labels = {"channel": "Send by", "days_before": "Days before", "send_time": "At"}
        widgets = {
            "days_before": forms.NumberInput(attrs={"min": 0, "max": CouncilReminder.MAX_DAYS_BEFORE}),
            "send_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        }
        help_texts = {"channel": "", "days_before": "", "send_time": ""}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        cast(forms.ChoiceField, self.fields["channel"]).choices = [
            (CouncilReminder.Channel.DISCORD, "Discord (#leadership-general)"),
            (CouncilReminder.Channel.EMAIL, CouncilReminder.Channel.EMAIL.label),
        ]


class GuildMeetingNoteAttachmentForm(forms.ModelForm):
    """A single attachment row — exactly one of file / url, enforced here (the user-facing guard)."""

    class Meta:
        model = GuildMeetingNoteAttachment
        fields = ["label", "file", "url", "sort_order"]
        widgets = {"sort_order": forms.HiddenInput()}

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        # Rows flagged for deletion skip the check — mirrors OrientationAvailabilityForm.
        if cleaned.get("DELETE"):
            return cleaned
        has_file = bool(cleaned.get("file"))
        has_url = bool(cleaned.get("url"))
        if has_file == has_url:  # both empty or both filled
            raise forms.ValidationError("Each attachment needs exactly one of: an uploaded file OR a link.")
        return cleaned


GuildMeetingNoteAttachmentFormSet = forms.inlineformset_factory(
    GuildMeetingNote,
    GuildMeetingNoteAttachment,
    form=GuildMeetingNoteAttachmentForm,
    extra=0,
    can_delete=True,
)


class LateCancelFeeFormMixin(forms.ModelForm):
    """A ``late_cancel_fee`` field in dollars, mapped to ``late_cancel_fee_cents`` on save (#456).

    Shared by the guild's orientation settings and the equipment's Hours & Limits form, which
    both carry the column under the same name. Blank normalizes to 0 (no fee), a fee free
    owner renders the field empty rather than "0", and a POST that does not carry the field at
    all (the templates render it only while Manage Features charges late fees) leaves the stored
    fee alone, so switching the site feature off and on never wipes what a lead set.
    """

    late_cancel_fee = forms.DecimalField(
        max_digits=6,
        decimal_places=2,
        required=False,
        label="Late cancellation fee",
        help_text=(
            "In dollars. Charged when a member cancels inside the cancellation notice window set in "
            "Manage Features. Blank means no fee."
        ),
        widget=forms.NumberInput(attrs={"placeholder": "No fee", "min": "0", "step": "0.01"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.late_cancel_fee_cents:
            self.fields["late_cancel_fee"].initial = Decimal(self.instance.late_cancel_fee_cents) / 100

    def clean_late_cancel_fee(self) -> int:
        """Normalize the dollar input to cents; blank means no fee, absent means unchanged."""
        if self.add_prefix("late_cancel_fee") not in self.data:
            return int(self.instance.late_cancel_fee_cents)
        fee = self.cleaned_data["late_cancel_fee"]
        if fee in (None, ""):
            return 0
        if not Decimal("0") <= fee <= Decimal("500"):
            raise forms.ValidationError("Enter a fee between $0 and $500.")
        return int(fee * 100)

    def save(self, commit: bool = True) -> Any:
        instance = super().save(commit=False)
        instance.late_cancel_fee_cents = self.cleaned_data["late_cancel_fee"]
        if commit:
            instance.save()
            self.save_m2m()
        return instance


#: The custom request switch's label, the same words on the guild and the equipment editors (#733).
CUSTOM_REQUESTS_LABEL = "Let members propose their own orientation time"


class GuildOrientationSettingsForm(LateCancelFeeFormMixin):
    """Edit a guild's guild-wide orientation switches.

    The lead-authored thank-you email lives on its own :class:`GuildThankyouEmailForm`
    (also on the Orientations tab). Per-orientation config — duration, price, seats,
    location — is edited per type on :class:`OrientationTypeFormSet`, not here. The late
    cancellation fee comes from :class:`LateCancelFeeFormMixin`; the Booking notice (#766)
    follows its shape: blank means 0, a POST without the field leaves the saved notice alone,
    and the model's own floor refuses a negative value.

    ``info`` is written in the rich-text editor and stored as its sanitized HTML, the way a
    class description is (``classes.forms._RichDescriptionMixin``): a body saved before the
    editor existed is plain text and stays as typed, so the page renders either.
    """

    class Meta:
        model = GuildOrientationSettings
        fields = [
            "is_enabled",
            "allow_custom_requests",
            "show_going",
            "info",
            "is_closed",
            "closed_message",
            "booking_notice_hours",
        ]
        widgets = {
            "info": RichBodyEditorWidget(),
            "closed_message": forms.TextInput(attrs={"placeholder": "On vacation till Sept 8"}),
        }
        labels = {
            "is_enabled": "Offer orientation booking on this guild's page",
            "allow_custom_requests": CUSTOM_REQUESTS_LABEL,
            "show_going": "Show how many people are going",
            "info": "Orientation info",
            "is_closed": "Temporarily closed for orientations",
            "closed_message": "Closed message",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Optional on the form so :meth:`clean_booking_notice_hours` can read blank as 0.
        self.fields["booking_notice_hours"].required = False

    def clean_info(self) -> str:
        return clean_rich_body(self.cleaned_data["info"])

    def clean_booking_notice_hours(self) -> int:
        """Blank means 0, any time before it starts; a POST without the field leaves the notice unchanged."""
        if self.add_prefix("booking_notice_hours") not in self.data:
            return int(self.instance.booking_notice_hours)
        hours = self.cleaned_data["booking_notice_hours"]
        return 0 if hours is None else int(hours)


def _clean_sliding_amounts(
    form: forms.BaseForm, minimum_name: str, suggested_name: str
) -> tuple[int, int | None] | None:
    """A sliding scale's minimum and suggestion in cents, or ``None`` with the refusals laid on their fields.

    The one rule for an orientation that is sliding scale (#636) and for a time that is (#1856):
    a minimum of $0 (or blank) or at least $1, a suggestion of at least the minimum and $1 (or
    blank), neither over $500.
    """
    cleaned = form.cleaned_data
    if minimum_name not in cleaned or suggested_name not in cleaned:
        return None
    floor = OrientationType.DONATION_FLOOR_CENTS
    ceiling = OrientationType.DONATION_CEILING_CENTS
    minimum, suggested = cleaned[minimum_name], cleaned[suggested_name]
    minimum_cents = 0 if minimum is None else int(minimum * 100)
    suggested_cents = None if suggested is None else int(suggested * 100)
    if minimum_cents < 0 or 0 < minimum_cents < floor:
        form.add_error(minimum_name, f"Set the minimum to $0 or at least {OrientationType.dollars(floor)}.")
        return None
    if minimum_cents > ceiling:
        form.add_error(minimum_name, OrientationType.DONATION_CEILING_MESSAGE)
        return None
    lowest = max(minimum_cents, floor)
    if suggested_cents is not None and suggested_cents < lowest:
        form.add_error(
            suggested_name, f"Set the suggestion to at least {OrientationType.dollars(lowest)}, or leave it blank."
        )
        return None
    if suggested_cents is not None and suggested_cents > ceiling:
        form.add_error(suggested_name, OrientationType.DONATION_CEILING_MESSAGE)
        return None
    return minimum_cents, suggested_cents


class PricedTypeSelect(forms.Select):
    """An orientation picker whose options say which have a fixed price above $0 (``data-priced``).

    Price for these times shows only while such a one is picked (``static/js/price_terms.js``).
    A model picker reads the instance its options already carry, so it costs no query; a plain
    choice list (My Hours) names its priced ones in :attr:`priced`.
    """

    priced: frozenset[str] = frozenset()

    def create_option(self, name: str, value: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        option = cast(dict[str, Any], super().create_option(name, value, *args, **kwargs))
        instance = getattr(value, "instance", None)
        if instance.is_paid if instance is not None else str(value) in self.priced:
            option["attrs"]["data-priced"] = ""
        return option


class _AbsentIsUnchanged:
    """A field the POST leaves out counts as untouched, whatever its row holds.

    The browser posts no disabled control: the whole price block while the picked orientation has
    no fixed price, and the numbers of an option not picked. Read as a change, every such row of a
    list that saves itself would be checked and written again with each edit of another row.
    """

    def has_changed(self, initial: Any, data: Any) -> bool:
        return data is not None and bool(super().has_changed(initial, data))  # type: ignore[misc]


class _PriceKindField(_AbsentIsUnchanged, forms.ChoiceField):
    pass


class _PercentField(_AbsentIsUnchanged, forms.IntegerField):
    pass


class _AmountField(_AbsentIsUnchanged, forms.DecimalField):
    pass


#: Price for these times (#1856): the fields each option shows, by option.
_PRICE_TERM_FIELDS = {
    PriceKind.REGULAR.value: (),
    PriceKind.PERCENT.value: ("percent_off",),
    PriceKind.SLIDING.value: ("sliding_minimum", "sliding_suggested"),
}


def add_price_terms_fields(form: forms.BaseForm, stored: PriceTerms, *, name: str = "") -> None:
    """Add Price for these times (#1856) to ``form``, starting from ``stored``; ``name`` leads each field's name.

    Rendered by ``hub/partials/_price_terms_fields.html`` and read by :func:`clean_price_terms`,
    on both one off forms, both shared hours editors and My Hours alike. Everything is optional
    to the browser: which numbers a time needs depends on the option picked.
    """

    def money(label: str, placeholder: str) -> _AmountField:
        widget = forms.NumberInput(attrs={"placeholder": placeholder, "min": "0", "max": "500", "step": "0.01"})
        return _AmountField(max_digits=6, decimal_places=2, required=False, label=label, widget=widget)

    fields: dict[str, forms.Field] = {
        "price_kind": _PriceKindField(
            required=False,
            choices=PriceKind.choices,
            widget=forms.RadioSelect(attrs={"x-model": "kind"}),
            label="Price for these times",
        ),
        "percent_off": _PercentField(
            required=False,
            label="Percent off",
            widget=forms.NumberInput(attrs={"placeholder": "1 to 99", "min": "1", "max": "99", "step": "1"}),
        ),
        "sliding_minimum": money("Minimum ($)", "0"),
        "sliding_suggested": money("Suggested amount ($)", "None"),
    }
    minimum, suggested = stored.sliding_minimum_cents, stored.sliding_suggested_cents
    initial = {
        "price_kind": stored.price_kind,
        "percent_off": stored.percent_off,
        "sliding_minimum": Decimal(minimum) / 100 if minimum else None,
        "sliding_suggested": Decimal(suggested) / 100 if suggested is not None else None,
    }
    for key, field in fields.items():
        form.fields[f"{name}{key}"] = field
        form.initial[f"{name}{key}"] = initial[key]


def _clean_sliding_terms(form: forms.BaseForm, name: str, price_cents: int, stored: PriceTerms) -> PriceTerms:
    """A sliding scale time's terms, or regular with the refusal laid on its field.

    The minimum sits below the regular price, or the time would discount nothing. Terms already
    ``stored`` are not refused for it: the price may have come down since they were set.
    """
    amounts = _clean_sliding_amounts(form, f"{name}sliding_minimum", f"{name}sliding_suggested")
    if amounts is None:
        return PriceTerms()
    terms = PriceTerms(
        price_kind=PriceKind.SLIDING.value, sliding_minimum_cents=amounts[0], sliding_suggested_cents=amounts[1]
    )
    if terms != stored and amounts[0] >= price_cents:
        regular = OrientationType.dollars(price_cents)
        form.add_error(f"{name}sliding_minimum", f"Set the minimum below the regular price, {regular}.")
        return PriceTerms()
    return terms


def clean_price_terms(
    form: forms.BaseForm, orientation_type: OrientationType | None, stored: PriceTerms, *, name: str = ""
) -> PriceTerms:
    """The price terms ``form`` asks for on times of ``orientation_type``, its refusals laid on the fields.

    Only an orientation with a fixed price above $0 may have them, so anything posted for another
    one (the control is hidden, or the POST was crafted) is not read and ``stored`` stands: the
    terms the row already holds for this same orientation, regular for any other. The numbers of
    an option not picked are hidden, so nothing wrong in them stops a save.
    """
    price_cents = orientation_type.price_cents if orientation_type is not None and orientation_type.is_paid else 0
    offered = price_cents > 0
    kind = str(form.cleaned_data.get(f"{name}price_kind") or "") if offered else ""
    for fields in (fields for option, fields in _PRICE_TERM_FIELDS.items() if option != kind):
        for field in fields:
            form.errors.pop(f"{name}{field}", None)
    if not kind:
        if not offered:
            form.errors.pop(f"{name}price_kind", None)
        return stored
    if kind == PriceKind.PERCENT:
        percent = form.cleaned_data.get(f"{name}percent_off")
        if percent is not None and 1 <= percent <= 99:
            return PriceTerms(price_kind=kind, percent_off=percent)
        if f"{name}percent_off" not in form.errors:
            form.add_error(f"{name}percent_off", "Enter a percent from 1 to 99.")
    if kind == PriceKind.SLIDING:
        return _clean_sliding_terms(form, name, price_cents, stored)
    return PriceTerms()


class OrientationTypeForm(forms.ModelForm):
    """One row of the Orientations list on the guild and equipment editors.

    ``price`` is entered in dollars ("15" or "15.50", never cents) and mapped to
    ``price_cents`` on save. Blank normalizes to 0 (free), and a free type renders
    the field empty, not "0". Price changes affect future checkouts only — live
    holds and paid bookings keep the amount they paid.

    "Sliding scale" (#636) swaps the price for a member-chosen amount: a minimum ($0, the
    default, or at least $1) and an optional suggestion (at least the minimum and at least
    $1), also in dollars. They are checked and saved only while the toggle is on, so the
    hidden fields of a fixed price type never block its save, and the stored price waits
    untouched for the toggle to go back off.

    "First orientation discount" (#1856) is a percent off the fixed price, and once it is set, who
    counts as first-time. The page offers them only with a price above $0; whatever it leaves
    out of the POST, or posts without a price, keeps what is stored (:meth:`_clean_first_discount`).
    """

    price = forms.DecimalField(
        max_digits=6,
        decimal_places=2,
        required=False,
        label="Price",
        widget=forms.NumberInput(attrs={"placeholder": "Free", "min": "0", "step": "0.01"}),
    )
    donation_minimum = forms.DecimalField(
        max_digits=6,
        decimal_places=2,
        required=False,
        label="Minimum",
        help_text="In dollars. Blank or 0 means members may pay nothing; otherwise at least $1.",
        widget=forms.NumberInput(attrs={"placeholder": "0", "min": "0", "max": "500", "step": "0.01"}),
    )
    donation_suggested = forms.DecimalField(
        max_digits=6,
        decimal_places=2,
        required=False,
        label="Suggested amount",
        help_text="Optional. In dollars, at least the minimum and at least $1. The booking form starts with it.",
        widget=forms.NumberInput(attrs={"placeholder": "None", "min": "0", "max": "500", "step": "0.01"}),
    )
    first_discount_percent = _PercentField(
        required=False,
        label="First orientation discount",
        widget=forms.NumberInput(
            attrs={
                "placeholder": "None",
                "min": "1",
                "max": "99",
                "step": "1",
            }
        ),
    )
    first_discount_scope = _PriceKindField(
        required=False,
        label="Who gets it",
        choices=FirstDiscountScope.choices,
        initial=FirstDiscountScope.GUILD.value,  # a new orientation's form reads no model default
        widget=forms.RadioSelect,
    )

    class Meta:
        model = OrientationType
        fields = [
            "name",
            "description",
            "booking_note",
            "thankyou_subject",
            "thankyou_body",
            "duration_minutes",
            "is_donation",
            "first_discount_percent",
            "first_discount_scope",
            "default_seats",
            "area",
            "default_location",
            "uses_equipment",
            "sort_order",
            "is_active",
            "photo",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Shop Basics"}),
            "uses_equipment": forms.CheckboxSelectMultiple,
            "description": forms.Textarea(attrs={"rows": 2}),
            "booking_note": RichTextEditorWidget(attrs={"rows": 4}),
            "thankyou_body": RichTextEditorWidget(attrs={"rows": 4}),
            # The row's pricing block (_orientation_type_pricing_fields.html) swaps Price for
            # the donation fields while this is on.
            "is_donation": forms.CheckboxInput(attrs={"x-model": "donation"}),
        }
        labels = {
            "name": "Name",
            "description": "Description (shown to members)",
            "booking_note": "Booking note",
            "thankyou_subject": "Follow-up email subject",
            "thankyou_body": "Follow-up email message",
            "duration_minutes": "Length (minutes)",
            "is_donation": "Sliding scale",
            "default_seats": "Seats per slot",
            "default_location": "Where to meet",
            "uses_equipment": "Equipment it uses",
            "sort_order": "Sort order",
            "is_active": "Active",
            "photo": "Photo",
        }
        # The model's help texts say "type"; the editors say "orientation" (#732).
        help_texts = {
            "default_seats": "Default capacity for new slots of this orientation.",
            "is_active": "Offer this orientation to members. An inactive one keeps its history but takes no new bookings.",
            "thankyou_subject": "Optional. The email a member gets once they are oriented. Blank uses the guild's Thank-you Email.",
            "thankyou_body": "Optional. Blank uses the guild's Thank-you Email.",
        }

    USES_EQUIPMENT_HINT = (
        "A booked slot holds each of these like a reservation. An open slot with no booking holds nothing. Optional."
    )
    USES_EQUIPMENT_OWNER_HINT = "An equipment orientation always holds its own equipment, even if you unselect it."

    def __init__(
        self,
        *args: Any,
        equipment_options: list[tuple[int, str]] | None = None,
        owner_equipment_id: int | None = None,
        owner_has_guild: bool = True,
        **kwargs: Any,
    ) -> None:
        """Bind the form, with the formset's shared "Equipment it uses" setup (#658).

        Args:
            equipment_options: The one shared choices list, built once by the formset so a page
                of rows runs one query, not one per row. Without it (a standalone form) the
                field lists active equipment plus whatever the type already uses. Any existing
                equipment validates either way.
            owner_equipment_id: The owning equipment on the equipment editor, where a blank row's
                instance has no owner yet; it starts selected there.
            owner_has_guild: False on the editor of equipment no guild runs, where a first
                orientation is the equipment's own (#1856).
        """
        super().__init__(*args, **kwargs)
        owner_id = self.instance.equipment_id or owner_equipment_id
        uses = cast(forms.ModelMultipleChoiceField, self.fields["uses_equipment"])
        uses.queryset = Equipment.objects.order_by("name")
        uses.choices = (
            equipment_options
            if equipment_options is not None
            else uses_equipment_options(
                self.instance.uses_equipment.all() if self.instance.pk else Equipment.objects.none()
            )
        )
        uses.help_text = self.USES_EQUIPMENT_HINT if owner_id is None else self.USES_EQUIPMENT_OWNER_HINT
        if owner_id is not None and self.instance.pk is None:
            uses.initial = [owner_id]
        if self.instance.pk and self.instance.price_cents:
            self.fields["price"].initial = Decimal(self.instance.price_cents) / 100
        if self.instance.pk and self.instance.donation_minimum_cents:
            self.fields["donation_minimum"].initial = Decimal(self.instance.donation_minimum_cents) / 100
        if self.instance.pk and self.instance.donation_suggested_cents is not None:
            self.fields["donation_suggested"].initial = Decimal(self.instance.donation_suggested_cents) / 100
        if not owner_has_guild:
            cast(forms.ChoiceField, self.fields["first_discount_scope"]).choices = [
                (FirstDiscountScope.GUILD.value, "New to this equipment"),
                (FirstDiscountScope.PAST_LIVES.value, FirstDiscountScope.PAST_LIVES.label),
            ]
        setup_location_field(
            self, hint="The area its slots use. A booked slot shows the area in use on its guild page. Optional."
        )

    @property
    def summary_name(self) -> str:
        """The row's name as typed, for its collapsed line (#732); "New orientation" while blank."""
        return str(self["name"].value() or "").strip() or "New orientation"

    @property
    def summary_meta(self) -> str:
        """The collapsed row's short line (#732): length, price and whether it is off, as typed.

        "60 min · $15", "45 min · Free", "90 min · Sliding scale · Inactive". Read from the
        bound values, so a row that failed to save shows what was entered. ``plOrientationRow``
        (static/js/orientation_row.js) composes the same line in the browser as it is edited.
        """
        parts = []
        duration = str(self["duration_minutes"].value() or "").strip()
        if duration:
            parts.append(f"{duration} min")
        if self["is_donation"].value():
            parts.append("Sliding scale")
        else:
            try:
                typed = Decimal(str(self["price"].value() or "0").strip() or "0")
            except ArithmeticError:
                typed = Decimal(0)
            # "NaN" and "Infinity" parse but cannot become cents; a refused row still re-renders.
            cents = int(typed * 100) if typed.is_finite() else 0
            parts.append(OrientationType.dollars(cents) if cents > 0 else "Free")
        if not self["is_active"].value():
            parts.append("Inactive")
        return " · ".join(parts)

    def clean_booking_note(self) -> str:
        return clean_rich_html(self.cleaned_data.get("booking_note") or "")

    def clean_thankyou_body(self) -> str:
        return clean_rich_html(self.cleaned_data.get("thankyou_body") or "")

    def clean_price(self) -> int:
        """Normalize the dollar input to cents — blank means free."""
        price = self.cleaned_data["price"]
        if price in (None, ""):
            return 0
        if not Decimal("0") <= price <= Decimal("500"):
            raise forms.ValidationError("Enter a price between $0 and $500.")
        return int(price * 100)

    def clean(self) -> dict[str, Any]:
        """Hold a sliding scale type's minimum and suggestion to the $1 floor (#636), only while it is on."""
        super().clean()
        cleaned = self.cleaned_data
        self._clean_first_discount()
        if not cleaned["is_donation"]:
            return cleaned
        amounts = _clean_sliding_amounts(self, "donation_minimum", "donation_suggested")
        if amounts is not None:
            cleaned["donation_minimum_cents"], cleaned["donation_suggested_cents"] = amounts
        return cleaned

    def _clean_first_discount(self) -> None:
        """Keep the stored first orientation discount wherever the page did not offer to change it (#1856).

        The percent shows only with a fixed price above $0, and Who gets it only with a percent.
        A hidden control is disabled, so the browser leaves it out: absent means unchanged, never
        cleared. Without a price nothing posted is read, so a hidden number never stops a save.
        """
        cleaned, stored = self.cleaned_data, self.instance
        # A refused price is not in cleaned_data: whether there is one is unknown, so the percent is still checked.
        offered = not cleaned["is_donation"] and cleaned.get("price", 1) > 0
        for name in ("first_discount_percent", "first_discount_scope"):
            if offered and self.add_prefix(name) in self.data:
                continue
            self.errors.pop(name, None)
            cleaned[name] = getattr(stored, name)
        cleaned["first_discount_scope"] = cleaned.get("first_discount_scope") or stored.first_discount_scope
        percent = cleaned.get("first_discount_percent")
        if offered and percent is not None and not 1 <= percent <= 99:
            self.add_error("first_discount_percent", "Enter a percent from 1 to 99, or leave it blank for none.")

    def save(self, commit: bool = True) -> OrientationType:
        """Save the type and its "Equipment it uses" list, keeping an equipment owner on it (#658).

        With commit=False the caller saves the instance and calls save_m2m; the one such
        caller (the new type on ``EquipmentForm``) drops the list field, so the model's own
        save lists the owner.
        """
        instance = cast(OrientationType, super().save(commit=False))
        instance.price_cents = self.cleaned_data["price"]
        if instance.is_donation:
            instance.donation_minimum_cents = self.cleaned_data["donation_minimum_cents"]
            instance.donation_suggested_cents = self.cleaned_data["donation_suggested_cents"]
        if commit:
            instance.save()
            self.save_m2m()
            # The editor may have unselected the owner; saving the list just removed it.
            instance.list_owner_equipment()
        return instance


class NewOrientationTypeForm(OrientationTypeForm):
    """The Add an Orientation page's form (#680): a Guild choice first, then every type field.

    The guild choices are exactly the guilds the request may add an orientation to
    (:func:`membership.permissions.guilds_for_new_orientation`), so a posted guild outside
    them fails as a field error and nothing is created; the select's options are not the
    boundary. The chosen guild becomes the new type's owner before the model checks run.
    """

    guild = forms.ModelChoiceField(queryset=Guild.objects.none(), label="Guild", empty_label="Choose a guild")

    field_order = ["guild"]

    def __init__(self, *args: Any, guilds: list[Guild], **kwargs: Any) -> None:
        """Bind the form with the guilds this viewer may add to.

        Args:
            guilds: The viewer's ``guilds_for_new_orientation``, already name ordered. One
                guild starts selected.
        """
        super().__init__(*args, **kwargs)
        choice = cast(forms.ModelChoiceField, self.fields["guild"])
        choice.queryset = Guild.objects.filter(pk__in=[guild.pk for guild in guilds]).order_by("name")
        if len(guilds) == 1:
            choice.initial = guilds[0].pk

    def clean(self) -> dict[str, Any]:
        """Own the type by the chosen guild, and refuse a name that guild already uses."""
        cleaned = super().clean()
        if "guild" not in cleaned:
            return cleaned
        guild: Guild = cleaned["guild"]
        self.instance.guild = guild
        if "name" in cleaned and guild.orientation_types.filter(name=cleaned["name"]).exists():
            self.add_error("name", f"{guild.name} already has an orientation with this name.")
        return cleaned


def uses_equipment_options(listed: QuerySet[Equipment]) -> list[tuple[int, str]]:
    """The "Equipment it uses" choices (#658): active equipment plus anything in ``listed``, by name.

    A retired item a type already lists stays offered, so saving the row never drops it.
    """
    offered = Equipment.objects.filter(Q(is_active=True) | Q(pk__in=listed.values("pk"))).order_by("name", "pk")
    return list(offered.values_list("pk", "name"))


class BaseOrientationTypeFormSet(forms.BaseInlineFormSet):
    """Guards type deletion at the FORMSET level — deleted forms skip per-form validation.

    Deleting a type would cascade-delete its slots AND its booking history, so a
    type with any booking can only be retired (the Active toggle), never deleted.

    It also builds the "Equipment it uses" choices once and prefetches each row's list
    (#658), so the editor runs the same queries however many rows it shows.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("queryset", OrientationType.objects.prefetch_related("uses_equipment"))
        super().__init__(*args, **kwargs)

    @cached_property
    def _equipment_options(self) -> list[tuple[int, str]]:
        """The shared choices: active equipment plus whatever this owner's types already use."""
        return uses_equipment_options(Equipment.objects.filter(orientation_types_using__in=self.get_queryset()))

    def get_form_kwargs(self, index: int | None) -> dict[str, Any]:
        owner_equipment_id = self.instance.pk if self.fk.name == "equipment" else None
        return {
            **super().get_form_kwargs(index),
            "equipment_options": self._equipment_options,
            "owner_equipment_id": owner_equipment_id,
            "owner_has_guild": owner_equipment_id is None or self.instance.guild_id is not None,
        }

    @staticmethod
    def _deletion_blocker(instance: OrientationType) -> str | None:
        """Why this saved type cannot be deleted, or ``None`` when it can.

        Booking history cascades away with the type; a hand-entered record (issue #465)
        and a gating equipment row would 500 on their PROTECT FKs. All three are guarded
        here for both the guild editor and the equipment tab (shared base).
        """
        if instance.bookings.exists():
            return "This orientation has booking history and can't be deleted. Turn off Active to retire it instead."
        if instance.records.exists():
            return "This orientation has recorded history and can't be deleted. Turn off Active to retire it instead."
        gated = list(instance.gated_equipment.values_list("name", flat=True))
        if gated:
            names = ", ".join(gated)
            return (
                f"This orientation is required by {names}. Clear that requirement first, "
                "or turn off Active to retire it instead."
            )
        return None

    def clean(self) -> None:
        super().clean()
        for form in self.deleted_forms:
            if not form.instance.pk:
                continue
            blocker = self._deletion_blocker(form.instance)
            if blocker is not None:
                raise forms.ValidationError(blocker)
        if any(self.errors):
            return
        # In-memory duplicate-name guard: uq_orienttype_equip_name is CONDITIONAL, so
        # Django's cross-form unique check skips it — two new same-named rows on the
        # equipment editor would IntegrityError. (The guild editor's plain constraint
        # is caught by Django first, so this only fires where that check can't.)
        seen_names: set[str] = set()
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE"):
                continue
            name = (data.get("name") or "").strip().casefold()
            if not name:
                continue
            if name in seen_names:
                raise forms.ValidationError(
                    f'Two orientations can\'t share the name "{data["name"]}". Give each one its own name.'
                )
            seen_names.add(name)


OrientationTypeFormSet = forms.inlineformset_factory(
    Guild, OrientationType, form=OrientationTypeForm, formset=BaseOrientationTypeFormSet, extra=0, can_delete=True
)

EquipmentOrientationTypeFormSet = forms.inlineformset_factory(
    Equipment,
    OrientationType,
    form=OrientationTypeForm,
    formset=BaseOrientationTypeFormSet,
    fk_name="equipment",
    extra=0,
    can_delete=True,
)


class EquipmentOrientationRequestsForm(forms.ModelForm):
    """The equipment Orientation tab's custom request switch (#733), the guilds' switch of the same label.

    Saved with the Orientations card's Save, under the ``orientreq`` prefix. The card posts
    :attr:`SHOWN_FIELD` beside it, and the save binds this form only when that marker
    arrives, so a post from a page drawn before the switch existed never reads the missing
    checkbox as off.
    """

    PREFIX: ClassVar[str] = "orientreq"
    SHOWN_FIELD: ClassVar[str] = "orientreq-shown"

    class Meta:
        model = Equipment
        fields = ["allow_custom_requests"]
        labels = {"allow_custom_requests": CUSTOM_REQUESTS_LABEL}


class GuildThankyouEmailForm(forms.ModelForm):
    """Edit a guild's lead-authored thank-you email.

    Lives on the Orientations tab of the guild editor — it is the orientation-lifecycle
    email, sent once an orientation is marked complete. The email *data* stays on
    :class:`~membership.models.GuildOrientationSettings`; only the editing UI lives here.
    The thank-you email is on by default and falls back to the standard copy, so enabling
    it needs no subject or body. Saving stamps ``thankyou_email_updated_at`` when a
    thank-you field changed.
    """

    class Meta:
        model = GuildOrientationSettings
        fields = [
            "thankyou_email_enabled",
            "thankyou_email_subject",
            "thankyou_email_body",
        ]
        widgets = {
            "thankyou_email_body": RichTextEditorWidget(attrs={"rows": 6}),
        }
        labels = {
            "thankyou_email_enabled": "Send a thank-you / next-steps email after orientation",
            "thankyou_email_subject": "Thank-you subject",
            "thankyou_email_body": "Thank-you message",
        }

    def clean_thankyou_email_body(self) -> str:
        return clean_rich_html(self.cleaned_data.get("thankyou_email_body") or "")

    _THANKYOU_EMAIL_FIELDS = ("thankyou_email_enabled", "thankyou_email_subject", "thankyou_email_body")

    def save(self, commit: bool = True) -> GuildOrientationSettings:
        if set(self.changed_data).intersection(self._THANKYOU_EMAIL_FIELDS):
            self.instance.thankyou_email_updated_at = timezone.now()
        return cast(GuildOrientationSettings, super().save(commit=commit))


class GuildWelcomeEmailForm(forms.ModelForm):
    """Edit a guild's lead-authored welcome email.

    Lives on the Welcome Email tab of the guild editor — it is the join-lifecycle email,
    sent once a member deliberately joins (the "Join This Guild" button with the welcome
    box checked). The email *data* stays on
    :class:`~membership.models.GuildOrientationSettings`; only the editing UI lives here.
    The welcome email is on by default and falls back to the standard copy, so enabling it
    needs no subject or body. Saving stamps ``welcome_email_updated_at`` when a welcome
    field changed.
    """

    class Meta:
        model = GuildOrientationSettings
        fields = [
            "welcome_email_enabled",
            "welcome_email_subject",
            "welcome_email_body",
        ]
        widgets = {
            "welcome_email_body": RichTextEditorWidget(attrs={"rows": 6}),
        }
        labels = {
            "welcome_email_enabled": "Send a welcome email when a member joins this guild",
            "welcome_email_subject": "Welcome subject",
            "welcome_email_body": "Welcome message",
        }

    def clean_welcome_email_body(self) -> str:
        return clean_rich_html(self.cleaned_data.get("welcome_email_body") or "")

    _WELCOME_EMAIL_FIELDS = ("welcome_email_enabled", "welcome_email_subject", "welcome_email_body")

    def save(self, commit: bool = True) -> GuildOrientationSettings:
        if set(self.changed_data).intersection(self._WELCOME_EMAIL_FIELDS):
            self.instance.welcome_email_updated_at = timezone.now()
        return cast(GuildOrientationSettings, super().save(commit=commit))


class GuildJoinForm(forms.Form):
    """The join-modal opt-ins: the welcome email plus an optional Discord announcement.

    Not persisted — it only carries the member's choices with the join POST. ``send_welcome``
    is checked by default (opt-out within the deliberate join, honoring "ask first").
    ``announce_discord`` is OFF by default (opt-in): it only posts a short celebratory message
    to the guild's own Discord channel when the member deliberately ticks it, and the toggle is
    only rendered for guilds that actually post to a channel. The view reads both off the POST.
    """

    send_welcome = forms.BooleanField(
        required=False,
        initial=True,
        label="Email me the guild's welcome email",
    )
    announce_discord = forms.BooleanField(
        required=False,
        initial=False,
        label="Announce on the guild's Discord channel",
    )


class GuildInviteForm(forms.Form):
    """The guild page's Invite panel (#1137): the members ticked, any active member by pk.

    The field takes every member someone may be invited as, not only the panel's list, so a
    member who joined while the panel was open is skipped by ``guild_invites.send_invites``
    rather than failing the whole send.
    """

    members = forms.ModelMultipleChoiceField(
        queryset=Member.objects.none(),
        error_messages={"required": "Pick at least one member to invite."},
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from membership.guild_invites import inviteable_members

        super().__init__(*args, **kwargs)
        cast(forms.ModelMultipleChoiceField, self.fields["members"]).queryset = inviteable_members()

    def error_summary(self) -> str:
        """The first problem, for the error toast."""
        return str(self.errors["members"][0])


# The shared slot length and break choices: the guild and equipment rule forms and the one
# time slot forms all read from these lists (Rule 20: no invented durations).
_SLOT_DURATION_CHOICES: list[tuple[str, str]] = [
    ("30", "30 minutes"),
    ("45", "45 minutes"),
    ("60", "1 hour"),
    ("90", "1.5 hours"),
    ("120", "2 hours"),
    ("180", "3 hours"),
]

_ORIENTATION_BUFFER_CHOICES: list[tuple[str, str]] = [
    ("0", "None"),
    ("15", "15 minutes"),
    ("30", "30 minutes"),
    ("60", "1 hour"),
]


def _duration_choice_label(minutes: int) -> str:
    """The label for a slot length that is not one of the shared duration choices (a 75 minute type)."""
    return f"{minutes} minutes"


def _append_duration_choice(field: forms.Field, minutes: int) -> None:
    """Append ``minutes`` to a duration ``<select>`` when it is off the shared list (the off-grid idiom)."""
    choice_field = cast(forms.ChoiceField, field)
    choices = cast("list[tuple[str, str]]", choice_field.choices)
    key = str(minutes)
    if key not in {choice_value for choice_value, _ in choices}:
        choice_field.choices = [*choices, (key, _duration_choice_label(minutes))]


class _OrientationTypeNameField(forms.ModelChoiceField):
    """An orientation picker labeled by name alone; the guild is the page it sits on (#532)."""

    def label_from_instance(self, obj: Any) -> str:
        return str(obj.name)


class OrientationAvailabilityForm(forms.ModelForm):
    """A single recurring orientation-availability row, for a guild or an equipment owner.

    Times are half-hour ``<select>`` dropdowns (Rule 19), not per-minute pickers; the
    "HH:MM" choice is parsed back to a ``datetime.time`` on clean, and an existing off-grid
    value is preserved via :func:`_seed_time_choice`. ``orientation_type`` is scoped to the
    owner's active types (plus the row's own type, so an existing row under a retired type
    still validates); it defaults to the owner's first active type. Slot length and break
    are optional: blank keeps one slot for the whole window (the row stays NULL); a length
    carves the window, and a saved off-list length round-trips as its own choice. The cadence
    is optional too: a POST without ``cadence`` stays weekly (the legacy shared-rows form
    never renders it), and every cadence but weekly needs its anchor date. A weekly rule may
    carry one all the same, and then runs from that day rather than from now. Last of the
    month shows only under a month based cadence (#430); the row hides it, not removes it,
    so :meth:`clean` drops a tick left under a week based one.
    """

    start_time = forms.ChoiceField(choices=half_hour_time_choices(required=True), label="Start time")
    end_time = forms.ChoiceField(choices=half_hour_time_choices(required=True), label="End time")
    # Optional so a POST without the field (the legacy shared-rows form in guild_edit.html
    # never renders it) stays weekly: clean_cadence turns the blank into weekly.
    cadence = forms.ChoiceField(
        required=False,
        choices=OrientationAvailability.Cadence.choices,
        initial=OrientationAvailability.Cadence.WEEKLY,
        label="Repeats",
    )
    anchor_date = forms.DateField(
        required=False,
        label="Starting on",
        help_text=(
            "The first day these hours run. Nothing is booked before it. Leave it blank on a weekly "
            "rule and the hours run from now. A monthly rule keeps this day's weekday of the month, "
            "for example the 2nd Tuesday. A 5th Tuesday only comes some months; turn on Last of "
            "the month for the last Tuesday every month."
        ),
        widget=forms.DateInput(
            # Same treatment as the one-off slot date: the whole field opens the picker, and
            # .pl-slot-date inverts the black picker icon on the dark theme.
            attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
        ),
    )
    last_of_month = forms.BooleanField(required=False, label="Last of the month")
    slot_minutes = forms.TypedChoiceField(
        coerce=int,
        empty_value=None,
        required=False,
        choices=[("", "Whole window"), *_SLOT_DURATION_CHOICES],
        label="Slot length",
    )
    # Optional so a row posted without it keeps the model default of no break
    # (clean_buffer_minutes turns the blank into 0).
    buffer_minutes = forms.TypedChoiceField(
        coerce=int,
        empty_value=None,
        required=False,
        choices=_ORIENTATION_BUFFER_CHOICES,
        label="Break between slots",
    )
    # Optional so the legacy shared rows form and the equipment editor, which never render
    # it, stay fixed: clean_booking_style turns the blank into fixed and refuses open where
    # it is not offered. RadioSelect renders as two .pl-chip labels; x-model drives the
    # row's Alpine state so the fixed only fields hide in place (#532).
    booking_style = forms.ChoiceField(
        required=False,
        choices=OrientationAvailability.BookingStyle.choices,
        initial=OrientationAvailability.BookingStyle.FIXED,
        widget=forms.RadioSelect(attrs={"x-model": "style"}),
        label="How members book",
    )

    class Meta:
        model = OrientationAvailability
        fields = [
            "orientation_type",
            "booking_style",
            "weekday",
            "cadence",
            "anchor_date",
            "last_of_month",
            "start_time",
            "end_time",
            "seats",
            "slot_minutes",
            "buffer_minutes",
            "is_active",
        ]
        labels = {"orientation_type": "Orientation"}
        field_classes = {"orientation_type": _OrientationTypeNameField}
        widgets = {"orientation_type": PricedTypeSelect}

    def __init__(
        self,
        *args: Any,
        guild: Guild | None = None,
        equipment: Equipment | None = None,
        orienter: Member | None = None,
        allow_open: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.allow_open = allow_open
        self._stored_type_id = self.instance.orientation_type_id
        self._stored_terms = self.instance.terms
        add_price_terms_fields(self, self._stored_terms)
        if guild is None and equipment is None and self.instance is not None and self.instance.guild_id is not None:
            guild = self.instance.guild
        if orienter is not None and self.instance is not None and self.instance.orienter_id is None:
            # Stamp the scope's person BEFORE validation: the model's clean reads orienter_id
            # for the open row rules (#532).
            self.instance.orienter = orienter
        type_field = cast(forms.ModelChoiceField, self.fields["orientation_type"])
        # A fixed row needs its type; an open row may say Any orientation, a NULL type (#532).
        # Where open is offered the model's clean refuses a fixed row with no type; where it
        # is not (shared rows, equipment), the field stays required.
        type_field.required = not allow_open
        allowed: Any = None
        if equipment is not None:
            allowed = equipment.owned_orientation_types.active()
            type_field.error_messages["invalid_choice"] = "Pick one of this equipment's orientations."
        elif guild is not None:
            allowed = OrientationType.objects.filter(guild=guild).active()
            type_field.error_messages["invalid_choice"] = "Pick one of this guild's orientations."
        else:
            type_field.error_messages["invalid_choice"] = "Pick one of this guild's orientations."
        if allowed is not None:
            if self.instance is not None and self.instance.pk and self.instance.orientation_type_id is not None:
                allowed = allowed | OrientationType.objects.filter(pk=self.instance.orientation_type_id)
            type_field.queryset = allowed.distinct()
            first_type = allowed.first()
            if first_type is not None:
                type_field.initial = first_type.pk
        type_field.empty_label = "Any orientation" if allow_open else None
        if self.instance and self.instance.pk:
            _seed_time_choice(self, "start_time", self.instance.start_time)
            _seed_time_choice(self, "end_time", self.instance.end_time)
            if self.instance.slot_minutes is not None:
                _append_duration_choice(self.fields["slot_minutes"], self.instance.slot_minutes)

    def clean_start_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["start_time"])

    def clean_end_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["end_time"])

    def clean_buffer_minutes(self) -> int:
        return cast("int | None", self.cleaned_data.get("buffer_minutes")) or 0

    def clean_cadence(self) -> str:
        return cast(str, self.cleaned_data["cadence"]) or str(OrientationAvailability.Cadence.WEEKLY)

    def clean_booking_style(self) -> str:
        posted = cast(str, self.cleaned_data.get("booking_style") or "")
        style = posted or str(OrientationAvailability.BookingStyle.FIXED)
        if style == OrientationAvailability.BookingStyle.OPEN and not self.allow_open:
            raise forms.ValidationError("Any time in the window is for a person's own hours in a guild.")
        return style

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        orientation_type = cleaned.get("orientation_type")
        same_type = orientation_type is not None and orientation_type.pk == self._stored_type_id
        self.instance.terms = clean_price_terms(
            self, orientation_type, self._stored_terms if same_type else PriceTerms()
        )
        # The start day rules (required off weekly, on the rule's weekday) live in the model's
        # clean(), which ModelForm runs after this and which the admin runs too; adding them
        # here as well rendered the same message twice.
        if cleaned.get("cadence") not in OrientationAvailability.MONTHS_BY_CADENCE:
            # Last of the month is hidden under a week based cadence, not absent from the POST.
            cleaned["last_of_month"] = False
        if cleaned.get("booking_style") == OrientationAvailability.BookingStyle.OPEN:
            # The fixed only fields are hidden on an open row, not absent from the POST: a
            # window has no seats, slot length or break, whatever the hidden inputs carried.
            cleaned["slot_minutes"] = None
            cleaned["buffer_minutes"] = 0
        start = cleaned.get("start_time")
        end = cleaned.get("end_time")
        if start and end and end <= start:
            self.add_error("end_time", "End time must be after the start time.")
            return cleaned
        slot_minutes = cleaned.get("slot_minutes")
        if start and end and slot_minutes:
            window_minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
            if window_minutes < slot_minutes:
                self.add_error("slot_minutes", "This window is shorter than one slot.")
        return cleaned


class _OrientationAvailabilityBaseFormSet(forms.BaseInlineFormSet):
    """One person's hours, saved together: :meth:`clean` compares the submitted rows with each other (#532)."""

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        rows = [
            form.instance
            for form in self.forms
            if form.cleaned_data and not form.cleaned_data.get("DELETE") and form.instance.is_active
        ]
        for index, row in enumerate(rows):
            for other in rows[index + 1 :]:
                if (
                    row.orienter_id is not None
                    and row.orienter_id == other.orienter_id
                    and row.weekday == other.weekday
                    and (row.is_open or other.is_open)
                    and row.start_time < other.end_time
                    and other.start_time < row.end_time
                ):
                    raise forms.ValidationError(
                        f"Two of these rows overlap on {row.get_weekday_display()}. "
                        "One person can be booked one way at a time."
                    )


OrientationAvailabilityFormSet = forms.inlineformset_factory(
    Guild,
    OrientationAvailability,
    form=OrientationAvailabilityForm,
    formset=_OrientationAvailabilityBaseFormSet,
    extra=0,
    can_delete=True,
)

# The equipment twin: no parent FK to inline on (an equipment rule has guild=None and is
# owned through its type), so a plain model formset scoped by the view's queryset.
EquipmentOrientationAvailabilityFormSet = forms.modelformset_factory(
    OrientationAvailability, form=OrientationAvailabilityForm, extra=0, can_delete=True
)


class OrientationSlotForm(forms.ModelForm):
    """Add a one off from the Upcoming Times card: a fixed slot, or an open window (#532).

    Date and half hour times are ``<select>`` dropdowns (Rule 20), plus an Orientor select
    whose choices are the guild's leadership and an "Any orientor (guild slot)" empty
    choice; a plain staff member gets the field locked to themselves (a crafted POST cannot
    override it). ``booking_style`` picks the shape. Fixed start times need an orientation,
    a duration and seats and save an :class:`OrientationSlot`. Any time in the window needs
    an end time and a person and saves an :class:`OrientationAvailabilityBlock`, for one
    orientation or, left at Any orientation, for all of the guild's. Either shape refuses to
    overlap the person's open window that day, and an open one off also refuses their fixed
    times: the one off twin of the recurring rows' overlap rule.
    """

    booking_style = forms.ChoiceField(
        required=False,
        choices=OrientationAvailability.BookingStyle.choices,
        initial=OrientationAvailability.BookingStyle.FIXED,
        widget=forms.RadioSelect(attrs={"x-model": "style"}),
        label="How members book",
    )
    date = forms.DateField(
        label="Date",
        widget=forms.DateInput(
            # Rule 14: the whole field opens the picker, and .pl-slot-date inverts the
            # black picker icon on the dark theme (reset under the light theme).
            attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
        ),
    )
    start_time = forms.ChoiceField(choices=half_hour_time_choices(required=True), label="Start time")
    end_time = forms.ChoiceField(required=False, choices=half_hour_time_choices(required=True), label="Until")
    duration_minutes = forms.TypedChoiceField(
        coerce=int, required=False, choices=_SLOT_DURATION_CHOICES, initial="60", label="Duration"
    )
    orientation_type = _OrientationTypeNameField(
        queryset=OrientationType.objects.none(),
        required=False,
        label="Orientation",
        empty_label="Any orientation",
        widget=PricedTypeSelect,
    )
    orienter = forms.ModelChoiceField(
        queryset=Member.objects.none(),
        required=False,
        label="Orientor",
        empty_label="Any orientor (guild slot)",
    )

    class Meta:
        model = OrientationSlot
        fields = ["seats", "location", "space_open", "space_note"]

    def __init__(
        self,
        *args: Any,
        guild: Guild,
        acting_member: Member | None = None,
        lock_to_acting: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._guild = guild
        self._acting_member = acting_member
        self._lock_to_acting = lock_to_acting
        add_price_terms_fields(self, PriceTerms())
        # Seats belong to a fixed slot only; clean() puts the model default back on an open one.
        self.fields["seats"].required = False
        type_field = cast(forms.ModelChoiceField, self.fields["orientation_type"])
        type_field.queryset = OrientationType.objects.filter(guild=guild).active()
        type_field.error_messages["invalid_choice"] = "Pick one of this guild's orientations."
        first_type = guild.first_active_orientation_type()
        if first_type is not None:
            type_field.initial = first_type.pk
        leadership_ids = {member.pk for member in guild.leadership_members()}
        orienter_field = cast(forms.ModelChoiceField, self.fields["orienter"])
        orienter_field.queryset = Member.objects.filter(pk__in=leadership_ids).order_by("full_legal_name")
        orienter_field.error_messages["invalid_choice"] = "Pick someone on this guild's staff."
        if acting_member is not None and acting_member.pk in leadership_ids:
            orienter_field.initial = acting_member.pk
        if lock_to_acting:
            orienter_field.widget = forms.HiddenInput()

    def clean_orienter(self) -> Member | None:
        if self._lock_to_acting:
            # Plain staff add slots for themselves only — whatever the POST carried.
            return self._acting_member
        return cast("Member | None", self.cleaned_data.get("orienter"))

    @property
    def is_open(self) -> bool:
        """True once a valid form describes an open window rather than a fixed slot."""
        return bool(self.cleaned_data.get("booking_style") == OrientationAvailability.BookingStyle.OPEN)

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        self.terms = clean_price_terms(self, cleaned.get("orientation_type"), PriceTerms())
        style = cleaned.get("booking_style") or str(OrientationAvailability.BookingStyle.FIXED)
        cleaned["booking_style"] = style
        is_open = style == OrientationAvailability.BookingStyle.OPEN
        if cleaned.get("seats") is None:
            # The Seats input is hidden on an open one off, and blank on a fixed one that
            # never touched it; the slot's own default is the honest value for both.
            cleaned["seats"] = OrientationSlot._meta.get_field("seats").default
        self._require_shape_fields(cleaned, is_open=is_open)
        if self.errors or not cleaned.get("date") or not cleaned.get("start_time"):
            return cleaned
        span = self._span(cleaned, is_open=is_open)
        if span is None:
            return cleaned
        starts_at, ends_at = span
        orienter = cleaned.get("orienter")
        clash = self._clash_message(orienter, starts_at, ends_at, is_open=is_open) if orienter is not None else None
        if clash is not None:
            self.add_error("start_time", clash)
            return cleaned
        cleaned["starts_at"] = starts_at
        cleaned["ends_at"] = ends_at
        return cleaned

    def _require_shape_fields(self, cleaned: dict[str, Any], *, is_open: bool) -> None:
        """Each shape's own required fields, as field errors: the widgets hide by style, so the form has to say."""
        if is_open:
            if cleaned.get("orienter") is None:
                self.add_error("orienter", "An open window needs a person.")
            if not cleaned.get("end_time"):
                self.add_error("end_time", "Pick when the window ends.")
            return
        if cleaned.get("orientation_type") is None:
            self.add_error("orientation_type", "Pick an orientation.")
        if not cleaned.get("duration_minutes"):
            self.add_error("duration_minutes", "Pick how long it runs.")

    def _span(self, cleaned: dict[str, Any], *, is_open: bool) -> tuple[datetime, datetime] | None:
        """The one off's aware span from the cleaned fields, or None after adding the error that stops it."""
        starts_at = timezone.make_aware(datetime.combine(cleaned["date"], _parse_time_choice(cleaned["start_time"])))
        if is_open:
            ends_at = timezone.make_aware(datetime.combine(cleaned["date"], _parse_time_choice(cleaned["end_time"])))
            if ends_at <= starts_at:
                self.add_error("end_time", "The window has to end after it starts.")
                return None
        else:
            ends_at = starts_at + timedelta(minutes=cleaned["duration_minutes"])
        if starts_at <= timezone.now():
            self.add_error("date", "Pick a time in the future.")
            return None
        return starts_at, ends_at

    @staticmethod
    def _clash_message(orienter: Member, starts_at: datetime, ends_at: datetime, *, is_open: bool) -> str | None:
        """One person, one calendar for a one off, or None when the span is clear.

        The person's open window that day clashes with either shape; their fixed times
        clash with an open one off only, because two fixed times may overlap (a lead
        publishing two orientations over the same hours on purpose).
        """
        windows = OrientationAvailabilityBlock.objects.upcoming().filter(
            orienter=orienter, starts_at__lt=ends_at, ends_at__gt=starts_at
        )
        if windows.exists():
            return (
                f"These hours overlap {orienter.staff_label}'s open window that day. "
                "One person can be booked one way at a time."
            )
        fixed = OrientationSlot.objects.filter(
            orienter=orienter, is_cancelled=False, starts_at__lt=ends_at, ends_at__gt=starts_at
        )
        if is_open and fixed.exists():
            return (
                f"These hours overlap {orienter.staff_label}'s fixed times that day. "
                "One person can be booked one way at a time."
            )
        return None

    def save(self, commit: bool = True) -> OrientationSlot:
        slot = cast(OrientationSlot, super().save(commit=False))
        slot.starts_at = self.cleaned_data["starts_at"]
        slot.ends_at = self.cleaned_data["ends_at"]
        slot.orientation_type = self.cleaned_data["orientation_type"]
        slot.orienter = self.cleaned_data["orienter"]
        slot.terms = self.terms
        if commit:
            slot.save()
        return slot

    def save_window(self) -> OrientationAvailabilityBlock:
        """Create the open window an any time one off describes (the form is valid and ``is_open``)."""
        return OrientationAvailabilityBlock.objects.create(
            guild=self._guild,
            orienter=cast(Member, self.cleaned_data["orienter"]),
            orientation_type=self.cleaned_data["orientation_type"],
            starts_at=self.cleaned_data["starts_at"],
            ends_at=self.cleaned_data["ends_at"],
            location=self.cleaned_data["location"],
            **self.terms.fields(),
        )


_TIME_KEY_RE = re.compile(r"^(slot|window):(\d+)$")


class OrientationTimesBulkCancelForm(forms.Form):
    """The Upcoming Times bulk cancel POST (#574): the card's ``selected`` keys, repeated.

    A key is ``slot:<pk>`` or ``window:<pk>`` (the card's ``data-time-key``). The field
    repeats, so ``clean`` reads ``self.data.getlist("selected")`` itself and sets
    ``cleaned_data["slot_pks"]`` and ``cleaned_data["window_pks"]``; anything that is
    not a key is ignored, so a tampered or stale value never raises. An empty
    selection is valid (the view then says there was nothing to cancel).
    """

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        slot_pks: list[int] = []
        window_pks: list[int] = []
        # The view binds request.POST, a QueryDict; the stubs only promise a Mapping.
        for value in cast("QueryDict", self.data).getlist("selected"):
            match = _TIME_KEY_RE.match(value)
            if match is None:
                continue
            kind, pk = match.groups()
            (slot_pks if kind == "slot" else window_pks).append(int(pk))
        cleaned["slot_pks"] = slot_pks
        cleaned["window_pks"] = window_pks
        return cleaned


@dataclass(frozen=True)
class RepeatPicker:
    """Everything ``hub/partials/_event_repeat_field.html`` draws: the Repeats select's options
    and value, the Custom builder's state, the summary, and what was refused."""

    pick: str
    options: list[tuple[str, str]]
    builder: Builder
    current_rule: str
    preview: Preview
    errors: list[str]

    @property
    def days(self) -> list[tuple[int, str, str, bool]]:
        """The weekday chips as ``(value, letter, name, on)``, Monday first."""
        return [(day, name[0], name, day in self.builder.days) for day, name in enumerate(WEEKDAY_NAMES)]

    @property
    def weekdays(self) -> list[tuple[int, str]]:
        """The builder's weekday choices, Monday first."""
        return list(enumerate(WEEKDAY_NAMES))

    @property
    def ordinals(self) -> tuple[tuple[int, str], ...]:
        """The builder's 1st to 4th and last."""
        return BUILDER_ORDINALS


class _RepeatFieldsMixin:
    """The composer's Repeats picker (#1780 part 2): the quick picks built from the start and
    the Custom builder, whose posted state becomes one rule (:func:`rule_for_pick`).

    Every field is optional and they are read together, because which builder field matters
    depends on the unit: a weekly rule's month controls are posted too (they are only hidden)
    and mean nothing. The partial draws the controls from :meth:`repeat_picker`, never from
    the fields themselves. ``repeat_current`` carries a stored rule the builder cannot say,
    for the pages that re-render the picker; the composer keeps its own event's rule instead.
    """

    fields: dict[str, forms.Field]
    cleaned_data: dict[str, Any]
    data: Any
    is_bound: bool

    def _add_repeat_fields(self) -> None:
        def weekday_field() -> forms.TypedChoiceField:
            return forms.TypedChoiceField(
                required=False, coerce=int, choices=[(str(day), name) for day, name in enumerate(WEEKDAY_NAMES)]
            )

        self.fields["repeat"] = forms.ChoiceField(required=False, label="Repeats", choices=Pick.choices)
        self.fields["repeat_interval"] = forms.IntegerField(required=False)
        self.fields["repeat_unit"] = forms.ChoiceField(
            required=False, choices=[(freq, unit) for freq, unit in FREQUENCY_UNITS.items()]
        )
        self.fields["repeat_days"] = forms.TypedMultipleChoiceField(
            required=False, coerce=int, choices=[(str(day), name) for day, name in enumerate(WEEKDAY_NAMES)]
        )
        self.fields["repeat_monthly"] = forms.ChoiceField(
            required=False, choices=[("day", "On day"), ("weekday", "On the")]
        )
        self.fields["repeat_month_day"] = forms.IntegerField(required=False)
        self.fields["repeat_ordinal"] = forms.TypedChoiceField(
            required=False, coerce=int, choices=[(str(n), word) for n, word in BUILDER_ORDINALS]
        )
        self.fields["repeat_weekday"] = weekday_field()
        self.fields["repeat_current"] = forms.CharField(required=False, max_length=200)

    def _repeat_local_start(self) -> datetime | None:
        """The start the picker builds from, on the local clock: the posted one when bound."""
        raise NotImplementedError

    def _repeat_stored_rule(self) -> str:
        """The rule ``Pick.CURRENT`` keeps."""
        raise NotImplementedError

    def _repeat_posted(self, local_start: datetime | None) -> tuple[str, Builder]:
        """The Repeats value and builder state: posted when bound, else read off the stored rule."""
        anchor = local_start.date() if local_start is not None else timezone.localdate()
        stored = self._repeat_stored_rule()
        if not self.is_bound:
            builder = Builder.from_rule(stored, anchor) if stored else None
            return pick_for_rule(stored, anchor), builder or Builder.for_start(anchor)
        data = getattr(self, "cleaned_data", {})
        base = Builder.for_start(anchor)

        def posted(name: str, default: Any) -> Any:
            value = data.get(name)
            return default if value in (None, "") else value

        builder = Builder(
            freq=posted("repeat_unit", base.freq),
            interval=posted("repeat_interval", base.interval),
            days=tuple(data.get("repeat_days") or ()),
            monthly=posted("repeat_monthly", base.monthly),
            month_day=posted("repeat_month_day", base.month_day),
            ordinal=posted("repeat_ordinal", base.ordinal),
            weekday=posted("repeat_weekday", base.weekday),
        )
        # A refused pick has left cleaned_data (add_error drops it), so it is read as posted.
        raw_pick = self.data.get("repeat") if hasattr(self.data, "get") else None
        pick = data.get("repeat") or (raw_pick if raw_pick in Pick.values else Pick.NONE)
        # A closed builder was never touched: it opens on the start being typed, not on the
        # start the page was drawn for.
        return pick, builder if pick == Pick.CUSTOM else base

    def write_repeat(self, event: CommunityEvent, starts: datetime) -> tuple[datetime, str]:
        """Put the picker's rule on ``event``, unless it is refused; the series' first date, and the refusal or "".

        A rule the picker writes is marked ``CUSTOM`` so the model's save keeps it rather than
        rebuilding one from the old Repeats choice. A start that is not one of the rule's dates
        (a Wednesday for "Mondays and Thursdays") moves to the first that is, at the same
        local time, so every calendar reads the same first date; the picker's note says so first.
        """
        local_start = timezone.localtime(starts)
        rule, problem = self.repeat_rule(local_start)
        if problem:
            return starts, problem
        event.rrule = rule
        event.recurrence = CommunityEvent.Recurrence.CUSTOM if rule else CommunityEvent.Recurrence.NONE
        first = first_fitting_start(rule, local_start) if rule else local_start
        return (starts if first == local_start else first), ""

    def repeat_rule(self, local_start: datetime) -> tuple[str, str]:
        """``(rule, problem)`` for the posted picker and ``local_start``; see :func:`rule_for_pick`."""
        pick, builder = self._repeat_posted(local_start)
        return rule_for_pick(pick, local_start, builder, current=self._repeat_stored_rule())

    def repeat_picker(self) -> RepeatPicker:
        """The picker as the partial draws it, with its summary for the start."""
        local_start = self._repeat_local_start()
        pick, builder = self._repeat_posted(local_start)
        stored = self._repeat_stored_rule()
        options = [
            (str(value), label) for value, label, _rule in quick_picks(local_start.date() if local_start else None)
        ]
        if pick in (Pick.MONTHLY, Pick.MONTHLY_LAST) and pick not in dict(options):
            pick = Pick.MONTHLY_LAST if pick == Pick.MONTHLY else Pick.MONTHLY
        current_rule = stored if pick == Pick.CURRENT and stored else ""
        if current_rule:
            options.append((Pick.CURRENT, sentence_for(current_rule)))
        options.append((Pick.CUSTOM, Pick.CUSTOM.label))
        errors = [str(error) for name in self.fields if name.startswith("repeat") for error in self.errors_for(name)]
        rule, problem = ("", "")
        if local_start is not None:
            rule, problem = self.repeat_rule(local_start)
        elif pick == Pick.CUSTOM:
            problem = builder.problem()
        if problem and problem not in errors:
            errors.append(problem)
        return RepeatPicker(
            pick=pick,
            options=options,
            builder=builder,
            current_rule=current_rule,
            preview=preview(rule, local_start, timezone.localdate()),
            errors=errors,
        )

    def errors_for(self, name: str) -> list[str]:
        """A field's errors once the form has been checked; none before."""
        errors = getattr(self, "_errors", None)
        return list(errors.get(name, [])) if errors else []


class CommunityEventForm(_RepeatFieldsMixin, _HeroCropMixin, forms.ModelForm):
    """Add/edit a FOG-native community event.

    Both of the form's opening questions are a **permission**, not a universal prompt
    (``can_choose_audience``, which the views take from ``editable_meeting_scopes``). Guild
    staff and admins are asked who the audience is, and picking members reveals a second
    question: what kind of member event this is. A plain member is asked neither — their
    event goes on the public calendar as a plain event, exactly as it did before #505.

    The choice is about *placement*, never secrecy: both Google calendars are open
    subscription feeds, so a member event is still visible to anyone, still posts to Discord
    and still has an open event page. The stored ``event_type`` is what the two answers add
    up to; nobody picks it directly.

    One form still serves three surfaces, and what differs between them is only whether the
    guild is already settled: pass ``guild`` (the guild's own Events tab) and the picker is
    removed because the page *is* the guild; leave it out (the admin Events tab, Propose an
    event) and the picker appears, listing ``guild_choices``. The datetime widgets are copied
    from :class:`OrientationSlotForm`.

    ``review_first`` is the composer for someone whose event is reviewed before it goes out
    (a "Can create events" holder, or the author of a proposal still in the review loop):
    the announce time, the reminders and the happening-now ping are the reviewer's call at
    approval, so the fields are dropped, and the page reads ``saves_announce`` (False),
    ``in_review`` (True) and ``submits_for_review`` (True) so the Save button promises a
    submit, never an announcement.

    The description is written in the rich-text editor and stored as its sanitized HTML
    (:func:`core.html_sanitize.clean_rich_body` keeps plain text as typed, so a description
    from before the editor, or a client without it, still saves). The photo carries the
    class composer's crop box (``_HeroCropMixin``), and an unsaved event's gallery files
    (``gallery_images`` in the multipart post) are checked here, before any save, and read
    back by the view from ``gallery_files``.
    """

    instance: CommunityEvent

    #: The only two kinds anyone picks here. Studio hours keep their own editor on the guild
    #: page, and the Guild Lead Meeting is written by the Meetings workspace, so neither is
    #: ever offered — and neither can be created through this form.
    KIND_CHOICES: ClassVar[list[tuple[str, str]]] = [
        (CommunityEvent.EventType.GUILD_MEETING, "Guild meeting"),
        (CommunityEvent.EventType.COMMUNITY, "Something else"),
    ]

    #: Stored types the composer never re-types: an existing row keeps what it holds and is
    #: shown no kind picker at all.
    PRESERVED_TYPES: ClassVar[set[str]] = {
        CommunityEvent.EventType.LEAD_MEETING,
        CommunityEvent.EventType.STUDIO_HOURS,
    }

    #: Types that cannot exist without a guild.
    _GUILD_REQUIRED_TYPES: ClassVar[set[str]] = {
        CommunityEvent.EventType.GUILD_MEETING,
        CommunityEvent.EventType.STUDIO_HOURS,
    }

    # The Event page card (#831, part 5). Declared here rather than generated so a goal of
    # zero is refused where it is typed: the model column allows it, and the page would show
    # a meter with nowhere to go.
    rsvp_goal = forms.IntegerField(
        required=False,
        min_value=1,
        label="RSVP goal",
        help_text="How many people you are aiming for. The page shows a meter towards it. Leave blank for none.",
    )
    # Not a model field: the form never writes the hold, it asks for one through
    # ``announces``, and ``CommunityEvent.hold_announcement`` alone decides whether it may be set.
    announcement_held = forms.BooleanField(required=False, label="Publish without announcing to members")

    class Meta:
        model = CommunityEvent
        fields = [
            "event_type",
            "guild",
            "title",
            "starts_at",
            "ends_at",
            "area",
            "space_open",
            "space_note",
            "location",
            "video_url",
            "description",
            "photo",
            "promo_video_url",
            "rsvp_goal",
            "pitch",
            "google_calendar_target",
            "publish_at",
            "remind_7d",
            "remind_3d",
            "remind_1d",
            "notify_happening_now",
        ]
        widgets = {
            "starts_at": forms.DateTimeInput(
                attrs={"type": "datetime-local", "onclick": "this.showPicker?.()"}, format="%Y-%m-%dT%H:%M"
            ),
            "ends_at": forms.DateTimeInput(
                attrs={"type": "datetime-local", "onclick": "this.showPicker?.()"}, format="%Y-%m-%dT%H:%M"
            ),
            "publish_at": forms.DateTimeInput(
                attrs={"type": "datetime-local", "onclick": "this.showPicker?.()"}, format="%Y-%m-%dT%H:%M"
            ),
            "description": RichBodyEditorWidget(),
        }

    def __init__(
        self,
        *args: Any,
        guild: Guild | None = None,
        can_choose_audience: bool = False,
        guild_choices: QuerySet[Guild] | None = None,
        review_first: bool = False,
        can_publish_quietly: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        for name in ("starts_at", "ends_at", "publish_at"):
            cast(forms.DateTimeField, self.fields[name]).input_formats = ["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"]
        self.fields["publish_at"].label = "Announce at"
        # A published event's announcement has already gone out, so its "Announce at" is a
        # record rather than a choice: the edit views never reschedule a live event, and the
        # field's "in the future" rule refused every save once the time it names had passed.
        self.announced: bool = (
            self.instance.pk is not None and self.instance.moderation_state == CommunityEvent.ModerationState.PUBLISHED
        )
        if self.announced:
            del self.fields["publish_at"]
        # Only a time that has passed is when it went out. A live event can still hold a future
        # one (the old form let a lead set it after publishing), and seeded rows hold none.
        publish_at = self.instance.publish_at
        self.went_out_on_schedule: bool = self.announced and publish_at is not None and publish_at <= timezone.now()
        # What a save does, read by the edit views to decide and by the page to say so, so the
        # Save button and the note can never promise something the view will not do. A new,
        # still-scheduled or draft event announces (now, or parks for its time; a draft that was
        # once live re-syncs but its announcement is deduped, #831); a live one sends nothing;
        # anything else is waiting on a reviewer, and approving it is what announces.
        self.saves_announce: bool = self.instance.pk is None or self.instance.moderation_state in (
            CommunityEvent.ModerationState.SCHEDULED,
            CommunityEvent.ModerationState.DRAFT,
        )
        # A draft taken down after its announcement went out: saving puts it back on the
        # calendars, and the Unpublish modal promised no second announcement, so the button
        # says "Save and publish" and the note says why (#831).
        self.republishes: bool = (
            self.instance.pk is not None
            and self.instance.moderation_state == CommunityEvent.ModerationState.DRAFT
            and self.instance.channel_announced_at is not None
        )
        self.in_review: bool = not (self.saves_announce or self.announced)
        self.review_first: bool = review_first
        self.submits_for_review: bool = review_first
        if review_first:
            # Approving is what announces, so the author is shown nothing about when: a new
            # event would otherwise read as "Save and announce" (saves_announce is true for
            # any unsaved row), and the send times would promise something the view will not do.
            for name in ("publish_at", *(toggle for toggle, _days in EVENT_SEND_TOGGLES)):
                del self.fields[name]
            self.saves_announce = False
            self.in_review = True
        self._setup_quiet_publish_field(can_publish_quietly=can_publish_quietly)
        self.fields["video_url"].label = "Video link"
        self.fields["promo_video_url"].label = "Promo video"
        self.fields["pitch"].label = "One line pitch"
        self.add_hero_crop_field()
        #: What is at the Location at the posted times (#1952), for the panel under it; None until a post is checked.
        self.room_check: RoomCheck | None = None
        #: The create-mode gallery uploads, checked in ``clean`` and added by the view after the save.
        self.gallery_files: list[UploadedFile] = []
        setup_location_field(self)
        # The free text keeps its own job beside the picker (#616): room details, an address or a link.
        self.fields["location"].label = "Address or room details"
        self._setup_audience_field(can_choose_audience=can_choose_audience)
        self._setup_kind_field(can_choose_audience=can_choose_audience, fixed_guild=guild)
        self._add_repeat_fields()
        if guild is None:
            guild_field = cast(forms.ModelChoiceField, self.fields["guild"])
            guild_field.required = False
            guild_field.label = "Guild"
            guild_field.empty_label = "No guild"
            if guild_choices is not None:
                guild_field.queryset = guild_choices
        else:
            # The guild is the page this form was opened from, so there is nothing to pick.
            del self.fields["guild"]

    def _setup_quiet_publish_field(self, *, can_publish_quietly: bool) -> None:
        """Offer "Publish without announcing to members" only where a save would announce.

        ``can_publish_quietly`` is the views' :func:`can_administer_events`: an admin or a
        Calendar Administrator, the people who publish directly. A review-first author never
        sees it (``saves_announce`` is already False for them), and neither does anyone on an
        event that is live, that told members anything before it was unpublished
        (``was_announced``), or whose announcement is still being sent, where there is nothing
        left to hold. Removing the field leaves the stored value alone, so a POST that sets it
        from anyone else is ignored, and a held event's hold survives their save.
        """
        event = self.instance
        self.offers_quiet_publish: bool = (
            can_publish_quietly
            and self.saves_announce
            and not event.was_announced
            and event.announcement_owed_since is None
        )
        if not self.offers_quiet_publish:
            del self.fields["announcement_held"]
            return
        self.fields["announcement_held"].initial = event.announcement_held

    @property
    def announces(self) -> bool:
        """What the save passes to ``schedule_or_go_live(announce=...)``: False only when ticked.

        Where the switch is not offered this is True, and the model keeps any stored hold.
        """
        return not (self.offers_quiet_publish and self.cleaned_data.get("announcement_held", False))

    def save(self, commit: bool = True) -> Any:
        """Save the event; an admin unticking the switch on a held event releases the hold.

        Releasing is the form's only write to the hold. Setting it is left to
        ``schedule_or_go_live(announce=False)``, which refuses an event that was announced.
        """
        if self.offers_quiet_publish and self.announces:
            self.instance.announcement_held = False
        return super().save(commit=commit)

    def _setup_audience_field(self, *, can_choose_audience: bool) -> None:
        """Turn the Google-calendar picker into the form's opening question, or remove it.

        Choosing the members calendar is a guild-staff and admin permission: everyone else's
        event goes on the public calendar, which is where a member's event has always gone.
        Removing the field leaves the stored value alone (the model default, PUBLIC, for a
        new event), so a plain member's save is byte-identical to the old one.

        The stored field keeps its name and its two values (#505 constraint); only the way it
        is asked changes. It stays forgiving about a missing value so a value-less POST falls
        back to PUBLIC rather than erroring.
        """
        if not can_choose_audience:
            del self.fields["google_calendar_target"]
            return
        field = self.fields["google_calendar_target"]
        field.required = False
        field.label = "Who is the audience?"
        field.help_text = (
            "This picks which of the two Google calendars it lands on: the members one is for "
            "guild meetings, council meetings, studio hours and the occasional members only "
            "meeting, and everything else belongs on the public one."
        )
        field.widget = forms.RadioSelect()
        field.choices = [  # type: ignore[attr-defined]  # ChoiceField setter propagates to the new widget
            (CommunityEvent.GoogleCalendarTarget.MEMBER, "Members"),
            (CommunityEvent.GoogleCalendarTarget.PUBLIC, "The public"),
        ]

    def _setup_kind_field(self, *, can_choose_audience: bool, fixed_guild: Guild | None) -> None:
        """Show the second question, or remove it.

        **Kind and audience are independent axes.** A guild meeting is usually public — that
        is what ``Meeting.add_to_calendar`` has always written — so the kind is asked of
        everyone who may answer it, whichever audience they pick. Tying it to the members
        answer silently re-typed a guild meeting to a general event on every edit.

        Only someone who may choose the audience is asked; for everyone else the answer is
        settled by :meth:`resolved_event_type` instead. A row whose stored type this form
        never writes keeps that type and is shown no picker either.
        """
        if not can_choose_audience or self.instance.event_type in self.PRESERVED_TYPES:
            del self.fields["event_type"]
            return
        field = self.fields["event_type"]
        field.required = False
        field.label = "What kind of event is this?"
        field.help_text = ""
        field.widget = forms.RadioSelect()
        field.choices = self.KIND_CHOICES  # type: ignore[attr-defined]  # setter propagates to the new widget
        if self.instance.pk is None:
            # model_to_dict seeds initial from the model default (a guild meeting), which is
            # only the right opening answer where a guild is already the context.
            self.initial["event_type"] = (
                CommunityEvent.EventType.GUILD_MEETING
                if fixed_guild is not None
                else CommunityEvent.EventType.COMMUNITY
            )

    def clean_google_calendar_target(self) -> str:
        """Coerce a blank/omitted picker value to the default PUBLIC calendar."""
        return self.cleaned_data.get("google_calendar_target") or CommunityEvent.GoogleCalendarTarget.PUBLIC

    def clean_description(self) -> str:
        return clean_rich_body(self.cleaned_data["description"])

    def clean_promo_video_url(self) -> str:
        """A link one of the video providers recognises, or blank; the field is optional."""
        from classes.video_providers import validate_video_url

        return validate_video_url(self.cleaned_data["promo_video_url"])

    def clean_publish_at(self) -> Any:
        """Blank ⇒ announce now (valid). A set time must be in the future and strictly
        before the event starts (announcing after it started is a mistake)."""
        publish_at = self.cleaned_data.get("publish_at")
        if publish_at is None:
            return publish_at
        if publish_at <= timezone.now():
            raise forms.ValidationError("Pick a time in the future.")
        starts = self.cleaned_data.get("starts_at")
        if starts is not None and publish_at >= starts:
            raise forms.ValidationError("The announcement time must be before the event starts.")
        return publish_at

    def resolved_event_type(self) -> str:
        """The stored ``event_type`` this submission settles on.

        **The audience never enters into it.** A guild meeting is a guild meeting whether it
        is open to the public or not; consulting the audience here re-typed one to a general
        event every time a lead edited its title, and took it off the guild's Next Meeting
        card with it.

        In order: a row this form never re-types keeps what it holds; an author who was asked
        gets the kind they picked; an author who was never asked leaves an existing row's kind
        exactly as they found it, so a plain member editing an owned proposal cannot undo what
        a staffer set. Only a brand-new unasked event is a general event, and that is spelled
        out rather than read off the instance because the model default for a new row is a
        guild meeting. Safe to call only after :meth:`clean`, which is where it is first used.
        """
        if self.instance.event_type in self.PRESERVED_TYPES:
            return str(self.instance.event_type)
        unasked = (
            str(self.instance.event_type) if self.instance.pk is not None else str(CommunityEvent.EventType.COMMUNITY)
        )
        if "event_type" not in self.fields:
            return unasked
        return str(self.cleaned_data.get("event_type") or unasked)

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        starts = cleaned.get("starts_at")
        ends = cleaned.get("ends_at")
        if starts and ends and ends <= starts:
            self.add_error("ends_at", "End time must be after the start.")
        if starts:
            self._clean_repeat(cleaned, starts)
        event_type = self.resolved_event_type()
        # Set both: ``construct_instance`` drives the field when it is on the form, and the
        # instance carries the answer when it is not (it raises on a cleaned_data key whose
        # field was removed, so writing only cleaned_data would break the guild-lead surface).
        self.instance.event_type = event_type
        if "event_type" in self.fields:
            cleaned["event_type"] = event_type
        if "guild" in self.fields:
            guild = cleaned.get("guild")
            # ``has_error`` keeps this off a field that already failed its own validation, so
            # a bad choice shows one message rather than two contradictory ones.
            if event_type in self._GUILD_REQUIRED_TYPES and guild is None and not self.has_error("guild"):
                # An author who was never asked the kind cannot be told to pick "the guild
                # this meeting belongs to" — they were shown no control that says meeting, so
                # name the thing they can actually see instead.
                if "event_type" in self.fields:
                    message = "Pick the guild this meeting belongs to."
                else:
                    message = (
                        "This one is a guild meeting, so it needs a guild. Pick one, or ask a lead if that looks wrong."
                    )
                self.add_error("guild", message)
            if event_type == CommunityEvent.EventType.LEAD_MEETING and guild is not None:
                self.add_error("guild", "A Guild Lead Meeting is makerspace wide. Choose No guild.")
        # The gallery files an unsaved event's composer posts with the form. Refused here, before
        # the view saves anything, because a save can already have announced the event.
        self.gallery_files = list(self.files.getlist("gallery_images")) if self.files else []
        if self.gallery_files:
            already = self.instance.gallery_images.count() if self.instance.pk else 0
            try:
                CommunityEvent.check_gallery_files(self.gallery_files, already=already)
            except forms.ValidationError as exc:
                self.add_error(None, exc.messages[0])
        return cleaned

    def _repeat_local_start(self) -> datetime | None:
        if self.is_bound:
            starts = getattr(self, "cleaned_data", {}).get("starts_at")
        else:
            starts = self.instance.starts_at
        return timezone.localtime(starts) if starts else None

    def _repeat_stored_rule(self) -> str:
        return str(self.instance.rrule)

    def _clean_repeat(self, cleaned: dict[str, Any], starts: datetime) -> None:
        """Write the picker's rule on the instance, and begin the series on its first date, the end moving with it."""
        first, problem = self.write_repeat(self.instance, starts)
        if problem:
            self.add_error("repeat", problem)
            return
        if first != starts:
            cleaned["starts_at"] = first
            if cleaned.get("ends_at"):
                cleaned["ends_at"] += first - timezone.localtime(starts)

    def _post_clean(self) -> None:
        """Once the instance carries a valid post, refuse a Location something else closes then (#1952)."""
        super()._post_clean()  # type: ignore[misc]  # django-stubs leaves BaseModelForm._post_clean out
        holds = self.saves_announce or self.submits_for_review or self.instance.holds_room
        if holds and not self.errors:
            state = self.instance.live_state if self.saves_announce else None
            if self.submits_for_review:
                state = CommunityEvent.ModerationState.PENDING
            self.refuse_taken_room(self.instance.check_room(state=state))

    def refuse_taken_room(self, check: RoomCheck) -> bool:
        """Keep what the check found for the page's panel; True, with an error on the form, when it refuses the save."""
        self.room_check = check
        if check.refuses:
            self.add_error(None, check.refusal)
        return check.refuses

    def send_rows(self) -> list[tuple[forms.BoundField, str]]:
        """The reminder and happening-now toggles, each with when it would go out.

        Reads the submitted start and repeat after a refused save and the stored ones otherwise.
        A live event's announce time is spent, so it never delays a send.
        """
        if self.is_bound:
            data = getattr(self, "cleaned_data", {})
            starts_at, publish_at = data.get("starts_at"), data.get("publish_at")
            rule = self.repeat_rule(timezone.localtime(starts_at))[0] if starts_at else ""
        else:
            starts_at = self.instance.starts_at
            rule = self.instance.rrule
            publish_at = None if self.announced else self.instance.publish_at
        hints = event_send_hints(starts_at=starts_at, rrule=rule, publish_at=publish_at, in_review=self.in_review)
        return [(self[name], hints[name]) for name, _days in EVENT_SEND_TOGGLES]


#: The editor's timing toggles: each field and how many days before a date it sends (0 is the
#: happening-now ping, as the date begins).
EVENT_SEND_TOGGLES: list[tuple[str, int]] = [*CommunityEvent.REMINDER_OFFSETS, ("notify_happening_now", 0)]


def _send_time_display(at: datetime) -> str:
    local = timezone.localtime(at)
    return f"{local.strftime('%a, %b %-d')} at {local.strftime('%-I:%M %p')}"


def event_send_hints(
    *,
    starts_at: datetime | None,
    rrule: str,
    publish_at: datetime | None,
    in_review: bool = False,
    now: datetime | None = None,
) -> dict[str, str]:
    """Each timing toggle's description, naming when it goes out for this start and repeat.

    The times come from :meth:`CommunityEvent.reminder_sends`, the method the scheduler fires
    from, so what the editor says is what happens. Worded the same whether the toggle is on or
    off, because the page does not re-render on a flip. With no start yet, each toggle just
    says what it is for.

    A send counts only if a cron tick at or after this save, and after a future announce time,
    is the one that checks it. Each tick checks the sends due before the next, so a send on
    the tick mark itself belongs to the tick before: that is why one due at the announce time
    never goes (the event is still scheduled when it is checked). A proposal's times hold only
    if it is approved by then, and say so. ``now`` is for specs that pin the clock.
    """
    series = bool(rrule)
    event = None
    if starts_at is not None:
        event = CommunityEvent(starts_at=starts_at, ends_at=starts_at + timedelta(hours=1), rrule=rrule)
    now = now or timezone.now()
    first_tick = next_tick(publish_at if publish_at is not None and publish_at > now else now)
    after = first_tick + timedelta(seconds=1)  # strictly after the mark: see above
    if_approved = ", if it's approved by then" if in_review else ""
    hints: dict[str, str] = {}
    for name, days in EVENT_SEND_TOGGLES:
        if days:
            span = "1 day" if days == 1 else f"{days} days"
            purpose = f"Send members a reminder {span} before {'each date' if series else 'it starts'}"
        else:
            purpose = "A ping to members as each date begins" if series else "A single ping to members when it begins"
        if event is None:
            hints[name] = f"{purpose}."
            continue
        found = event.next_reminder_send(days, after=after)
        if found is None:
            hints[name] = f"{purpose}. Too late for this event, so it won't send."
        elif series and days:
            send, date_start = found
            when = f"{_send_time_display(send)}, for {date_start.strftime('%a, %b %-d')}"
            hints[name] = f"{purpose}. Next: {when}{if_approved}."
        elif series:
            hints[name] = f"{purpose}. Next: {_send_time_display(found[0])}{if_approved}."
        else:
            hints[name] = f"{purpose}: {_send_time_display(found[0])}{if_approved}."
    return hints


class EventRepeatForm(_RepeatFieldsMixin, forms.Form):
    """The editor's Repeats picker on its own, re-drawn as the start or the picker changes.

    The start and the picker arrive exactly as the editor's inputs hold them. With no event to
    read, a stored rule the builder cannot say comes back as ``repeat_current``, and one that
    does not parse is treated as none.
    """

    starts_at = forms.DateTimeField(required=False, input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"])

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._add_repeat_fields()

    def _repeat_local_start(self) -> datetime | None:
        starts = self.cleaned_data.get("starts_at")
        return timezone.localtime(starts) if starts else None

    def _repeat_stored_rule(self) -> str:
        rule = str(self.cleaned_data.get("repeat_current") or "")
        try:
            RepeatRule.parse(rule)
        except ValueError:
            return ""
        return rule

    def picker(self) -> RepeatPicker:
        """Check the posted values, then :meth:`repeat_picker`."""
        self.is_valid()
        return self.repeat_picker()


class EventRoomForm(EventRepeatForm):
    """The editor's Location, times and repeat on their own, for the live clash check (#1952). Saves nothing.

    ``event`` is the event being edited, or a new one; the posted values are laid over it in memory, so the
    answer is the one a save would get.
    """

    #: No series is older than this; an earlier year is one still being typed.
    EARLIEST_YEAR: ClassVar[int] = 2000

    ends_at = forms.DateTimeField(required=False, input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"])

    def __init__(self, *args: Any, event: CommunityEvent, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.event = event
        self.fields["area"] = forms.ModelChoiceField(
            queryset=Location.objects.offered(current_id=event.area_id), required=False
        )

    def _repeat_stored_rule(self) -> str:
        """The rule "current" keeps: the event's own, never the one the request names."""
        return str(self.event.rrule)

    def check(self, *, state: str | None = None) -> RoomCheck:
        """What is there then; nothing while the Location or the times are missing, wrong or absurd.

        Half typed years reach here (0202, 9999), so a start past the horizon or a stretch longer than it is
        answered with nothing rather than worked out. The save has its own say. ``state`` is the one the save
        would put the event in; None keeps its own.
        """
        if not self.is_valid():
            return ROOM_FREE
        area, starts, ends = (self.cleaned_data[name] for name in ("area", "starts_at", "ends_at"))
        if area is None or starts is None or ends is None or not timedelta(0) < ends - starts <= ROOM_HORIZON:
            return ROOM_FREE
        if not self.EARLIEST_YEAR <= starts.year <= (timezone.now() + ROOM_HORIZON).year:
            return ROOM_FREE
        first, problem = self.write_repeat(self.event, starts)
        if problem:
            return ROOM_FREE
        self.event.area = area
        self.event.starts_at, self.event.ends_at = first, first + (ends - starts)
        return self.event.check_room(state=state)


class EventSendTogglesForm(EventRepeatForm):
    """The editor's timing toggles on their own, re-rendered with fresh times as the start changes.

    The start, repeat and announce time arrive exactly as the editor's inputs hold them; the
    toggles are the model's own form fields, so the swapped-in rows match the page's.
    """

    publish_at = forms.DateTimeField(required=False, input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"])
    in_review = forms.BooleanField(required=False)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields.update(forms.fields_for_model(CommunityEvent, fields=[name for name, _days in EVENT_SEND_TOGGLES]))

    def send_rows(self) -> list[tuple[forms.BoundField, str]]:
        """The toggles with their times; a start or repeat that does not parse just gets no time."""
        self.is_valid()
        data = self.cleaned_data
        local_start = self._repeat_local_start()
        hints = event_send_hints(
            starts_at=data.get("starts_at"),
            rrule=self.repeat_rule(local_start)[0] if local_start else "",
            publish_at=data.get("publish_at"),
            in_review=bool(data.get("in_review")),
        )
        return [(self[name], hints[name]) for name, _days in EVENT_SEND_TOGGLES]


_STUDIO_HOURS_WEEKDAYS: list[tuple[str, str]] = [
    ("0", "Monday"),
    ("1", "Tuesday"),
    ("2", "Wednesday"),
    ("3", "Thursday"),
    ("4", "Friday"),
    ("5", "Saturday"),
    ("6", "Sunday"),
]


def _next_weekday_anchor(weekday: int, start: time) -> datetime:
    """The next occurrence of ``weekday`` at ``start`` (aware, Portland local); rolls to the
    following week if this week's slot has already passed. The WEEKLY series then repeats off it."""
    now = timezone.localtime()
    days_ahead = (weekday - now.weekday()) % 7
    anchor = timezone.make_aware(datetime.combine(now.date() + timedelta(days=days_ahead), start))
    if anchor <= now:
        anchor = timezone.make_aware(datetime.combine(now.date() + timedelta(days=days_ahead + 7), start))
    return anchor


class StudioHoursForm(forms.ModelForm):
    """One weekly studio-hours block, edited as weekday + start/end time (+ optional location/note).

    A light *translating* ModelForm over :class:`CommunityEvent`: the friendly declared fields map
    to a WEEKLY, PUBLIC-targeted ``STUDIO_HOURS`` row on :meth:`save`, and on edit are derived back
    from the row's anchor. The guild FK is pinned via ``form_kwargs`` (this is a modelformset, not an
    inline formset). The times are half-hour ``<select>`` dropdowns (Rule 19) — the "HH:MM" choice
    is parsed back to a ``datetime.time`` on clean, and an existing off-grid value is preserved.
    """

    weekday = forms.ChoiceField(choices=_STUDIO_HOURS_WEEKDAYS, label="Day")
    # Both times open on a blank choice so a new row on the self saving editor (#575) stays a
    # half typed row, skipped rather than refused, until both are picked; the fields are still
    # required, so a blank one posted for real is refused as before.
    start_time = forms.ChoiceField(choices=half_hour_time_choices(required=False), label="From")
    end_time = forms.ChoiceField(choices=half_hour_time_choices(required=False), label="To")
    location = forms.CharField(label="Location", required=False, max_length=200)
    note = forms.CharField(label="Note", required=False, max_length=500)

    class Meta:
        model = CommunityEvent
        fields: list[str] = []

    def __init__(self, *args: Any, guild: Guild, **kwargs: Any) -> None:
        self._guild = guild
        super().__init__(*args, **kwargs)
        instance = self.instance
        if instance is not None and instance.pk:
            local_start = timezone.localtime(instance.starts_at)
            local_end = timezone.localtime(instance.ends_at)
            self.fields["weekday"].initial = str(local_start.weekday())
            _seed_time_choice(self, "start_time", local_start.time())
            _seed_time_choice(self, "end_time", local_end.time())
            self.fields["location"].initial = instance.location
            self.fields["note"].initial = instance.description

    def clean_start_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["start_time"])

    def clean_end_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["end_time"])

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        start = cleaned.get("start_time")
        end = cleaned.get("end_time")
        if start and end and end <= start:
            self.add_error("end_time", "End time must be after start time.")
        return cleaned

    def save(self, commit: bool = True) -> CommunityEvent:
        event = self.instance
        event.guild = self._guild
        event.event_type = CommunityEvent.EventType.STUDIO_HOURS
        event.recurrence = CommunityEvent.Recurrence.WEEKLY
        event.google_calendar_target = CommunityEvent.GoogleCalendarTarget.PUBLIC
        event.moderation_state = CommunityEvent.ModerationState.PUBLISHED
        event.title = f"{self._guild.name} Studio Hours"
        weekday = int(self.cleaned_data["weekday"])
        event.starts_at = _next_weekday_anchor(weekday, self.cleaned_data["start_time"])
        anchor_date = timezone.localtime(event.starts_at).date()
        event.ends_at = timezone.make_aware(datetime.combine(anchor_date, self.cleaned_data["end_time"]))
        event.location = self.cleaned_data.get("location") or ""
        event.description = self.cleaned_data.get("note") or ""
        if commit:
            event.save()
        return event


StudioHoursFormSet = forms.modelformset_factory(
    CommunityEvent, form=StudioHoursForm, fields=[], extra=0, can_delete=True
)


class EventDecisionForm(forms.Form):
    """A reviewer's decision on a proposed event (approve / request changes / decline).

    ``notes`` is required for the two outcomes that send the proposer a reason
    (changes / decline), so an empty note is a real validation error — never a silent
    redirect. Approvals need no note.
    """

    DECISION_CHOICES = [("approve", "Approve"), ("changes", "Request changes"), ("decline", "Decline")]

    decision = forms.ChoiceField(choices=DECISION_CHOICES)
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        decision = cleaned.get("decision")
        notes = (cleaned.get("notes") or "").strip()
        if decision in ("changes", "decline") and not notes:
            self.add_error("notes", "Add a note so the proposer knows why.")
        return cleaned


class EventDateForm(forms.Form):
    """The ``?date=`` a link to an event page names (``CommunityEvent.date_query``).

    Optional and forgiving: a link with no date, or with one that is not a date of the event,
    opens the page on the event's next date, so a stale or hand-edited link never errors.
    """

    date = forms.DateField(required=False, input_formats=["%Y-%m-%d"])

    # Nothing links further out than this; a date near the calendar's end overflows the lookup.
    _REACH = timedelta(days=3660)

    def clean_date(self) -> date_type | None:
        on = cast(date_type | None, self.cleaned_data["date"])
        if on is not None and abs(on - timezone.localdate()) > self._REACH:
            raise forms.ValidationError("No event page links to a date that far away.")
        return on

    def occurrence_start(self, event: CommunityEvent) -> datetime:
        """The start of the date the link names, or of the event's next date."""
        on = self.cleaned_data["date"] if self.is_valid() else None
        return event.occurrence_start(on)


#: The id of the hidden form the Skip a Stretch inputs belong to: they sit inside the composer's own
#: ``<form>``, which a form may not nest, so they point at it with the ``form`` attribute.
SKIP_STRETCH_FORM_ID = "event-skip-stretch"


def _skip_date_widget() -> forms.DateInput:
    """A date picker for the Skip a Stretch pair: the whole field opens it, and ``.pl-slot-date`` inverts its icon on the dark theme."""
    return forms.DateInput(
        attrs={
            "type": "date",
            "class": "pl-slot-date",
            "form": SKIP_STRETCH_FORM_ID,
            "onclick": "try { this.showPicker() } catch (e) {}",
        }
    )


class EventSkipDatesForm(forms.Form):
    """A post from the composer's Skipped Dates card (#1760): Skip or Restore one date, or Skip a stretch.

    One date posts ``first`` alone; a stretch posts ``first`` and ``last``. The work is the
    event's own (:meth:`CommunityEvent.skip_dates`, :meth:`CommunityEvent.restore_date`), and
    :meth:`save` returns the line the composer shows afterwards.
    """

    class Action(TextChoices):
        SKIP = "skip", "Skip"
        RESTORE = "restore", "Restore"

    #: The longest stretch one action skips; a mistyped year would otherwise skip a decade of dates.
    MAX_STRETCH = timedelta(days=366)

    action = forms.ChoiceField(choices=Action.choices)
    first = forms.DateField(label="First date", input_formats=["%Y-%m-%d"], widget=_skip_date_widget())
    last = forms.DateField(label="Last date", required=False, input_formats=["%Y-%m-%d"], widget=_skip_date_widget())

    def __init__(self, *args: Any, event: CommunityEvent, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.event = event

    def clean(self) -> dict[str, Any]:
        super().clean()
        cleaned = self.cleaned_data
        if self.errors:
            return cleaned
        if not self.event.is_recurring:
            raise forms.ValidationError("Only a repeating event has dates to skip.")
        first: date_type = cleaned["first"]
        last: date_type = cleaned["last"] or first
        if cleaned["action"] == self.Action.SKIP:
            if first < timezone.localdate():
                raise forms.ValidationError("Pick dates from today on.")
            if last < first:
                raise forms.ValidationError("The last date comes before the first.")
            if last - first > self.MAX_STRETCH:
                raise forms.ValidationError("Skip up to a year of dates at a time.")
        cleaned["last"] = last
        return cleaned

    @property
    def refusal(self) -> str:
        """The first reason the post was refused, for the composer's error line."""
        return str(next(iter(self.errors.values()))[0])

    def save(self, *, by: User) -> str:
        """Skip or restore the dates and say what happened, for the composer's success line."""
        first: date_type = self.cleaned_data["first"]
        last: date_type = self.cleaned_data["last"]
        named = first.strftime("%a, %b %-d, %Y")
        if self.cleaned_data["action"] == self.Action.RESTORE:
            if self.event.restore_date(first, by=by):
                return f"Restored {named}."
            return f"{named} was not skipped."
        skipped = self.event.skip_dates(first, last, by=by)
        if first == last:
            return f"Skipped {named}." if skipped else f"{named} is not a date of this event, or is skipped already."
        if not skipped:
            return "No dates of this event to skip in that stretch."
        return f"Skipped {len(skipped)} date{'' if len(skipped) == 1 else 's'}."


#: The party size select on the event page and the Guest list: 1 to MAX_RSVP_PARTY_SIZE.
PARTY_SIZE_CHOICES = [(n, str(n)) for n in range(1, MAX_RSVP_PARTY_SIZE + 1)]


def _party_size_field(label: str, *, required: bool = True) -> forms.TypedChoiceField:
    """A party size select, 1 to MAX_RSVP_PARTY_SIZE, coerced to an int."""
    return forms.TypedChoiceField(choices=PARTY_SIZE_CHOICES, coerce=int, initial=1, required=required, label=label)


class EventGuestRSVPForm(forms.Form):
    """Count me in on the public event page for someone with no account (#831, part 4).

    Name, email, an optional phone, a party size and the updates opt-in; the view hands the
    clean values to :meth:`CommunityEvent.rsvp_guest`, where the email is the dedupe.
    ``website`` is a honeypot: a visually hidden field a person never sees and a bot that
    fills every field does. The view answers a tripped one exactly like a success and writes
    nothing, so the bot learns nothing; :attr:`honeypot_tripped` reads the raw POST so the
    answer is the same whether or not the rest validates.
    """

    name = forms.CharField(max_length=120, label="Your name")
    email = forms.EmailField(label="Email")
    phone = forms.CharField(max_length=40, required=False, label="Phone (optional)")
    party_size = _party_size_field("How many people, you included")
    wants_updates = forms.BooleanField(required=False, label="Email me updates about this event")
    website = forms.CharField(
        required=False,
        label="Leave this field empty",
        widget=forms.TextInput(attrs={"autocomplete": "off", "tabindex": "-1", "aria-hidden": "true"}),
    )

    @property
    def honeypot_tripped(self) -> bool:
        """Whether the hidden field came back filled: a bot, answered like a success."""
        return bool(str(self.data.get("website", "")).strip())

    def save(self, event: CommunityEvent) -> EventRSVP:
        """Write or update the guest's RSVP on ``event`` from the clean values.

        An email that belongs to a member already on the list is that member filling the form
        logged out: their RSVP takes the new party size and no second row counts them twice.
        """
        data = self.cleaned_data
        member_rsvp = event.member_rsvp_for_email(data["email"])
        if member_rsvp is not None:
            # member_rsvp_for_email only returns rows with a member.
            event.set_member_party_size(cast(Member, member_rsvp.member), data["party_size"])
            member_rsvp.party_size = data["party_size"]
            return member_rsvp
        return event.rsvp_guest(
            name=data["name"],
            email=data["email"],
            phone=data["phone"],
            party_size=data["party_size"],
            wants_updates=data["wants_updates"],
        )


class EventMemberRSVPForm(forms.Form):
    """The signed-in member's RSVP on the event page: one tap, with a party size beside it.

    A bare POST (no fields) is the one-tap toggle bringing one person, so the Discord-style
    button keeps working; ``party_size`` sizes a new RSVP, and ``update`` changes the size of
    one the member already has.
    """

    party_size = _party_size_field("How many people, you included", required=False)
    update = forms.BooleanField(required=False)

    def clean_party_size(self) -> int:
        """A one-tap POST carries no party size: the member brings one person, themselves."""
        return cast(int, self.cleaned_data["party_size"] or 1)


class EventStaffGuestForm(forms.Form):
    """Add a guest on the Guest list tab (#831, part 4): name, email, people and a staff note.

    The same upsert as the public page, stamped ``Added by staff``: a repeat email updates the
    row (the note included) rather than adding a second person.
    """

    name = forms.CharField(max_length=120, label="Name")
    email = forms.EmailField(label="Email")
    party_size = _party_size_field("People")
    note = forms.CharField(max_length=200, required=False, label="Note (staff only)")

    def save(self, event: CommunityEvent) -> EventRSVP:
        """Write or update the guest's RSVP on ``event`` as a staff addition."""
        data = self.cleaned_data
        return event.rsvp_guest(
            name=data["name"],
            email=data["email"],
            party_size=data["party_size"],
            source=EventRSVP.Source.STAFF,
            note=data["note"],
        )


class OrientationCustomRequestForm(forms.Form):
    """A member proposing their own orientation time when no posted slot works.

    ``orientation_type`` picks which of the guild's orientations they want — its
    duration and price size the one-off slot and the checkout (issue #282). Every
    active type of the guild is offered.
    """

    orientation_type = forms.ModelChoiceField(
        queryset=OrientationType.objects.none(),
        label="Which orientation?",
        empty_label=None,
    )
    starts_at = forms.DateTimeField(
        label="Preferred time",
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"],
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local", "onclick": "this.showPicker?.()"}, format="%Y-%m-%dT%H:%M"
        ),
    )
    note = forms.CharField(label="Note (optional)", required=False, widget=forms.Textarea(attrs={"rows": 2}))

    #: False whenever the picker would be empty (the guild has no active type), so the
    #: page can hide the whole block rather than offer a dropdown with nothing in it.
    has_types = False

    def __init__(
        self,
        *args: Any,
        guild: Guild | None = None,
        equipment: Equipment | None = None,
        new_type_ids: Collection[int] = (),
        **kwargs: Any,
    ) -> None:
        """``new_type_ids`` are the types the member would get at their first orientation discount (#1856),
        so the guild page's form can say so as they pick, and post the price it showed."""
        super().__init__(*args, **kwargs)
        if equipment is not None:
            # The equipment road (#733) posts one card's type as a hidden input; no picker renders.
            type_field = cast(forms.ModelChoiceField, self.fields["orientation_type"])
            type_field.queryset = (
                OrientationType.objects.filter(equipment=equipment).active().select_related("equipment")
            )
            type_field.error_messages["invalid_choice"] = "Pick one of this equipment's orientations."
        if guild is not None:
            type_field = cast(forms.ModelChoiceField, self.fields["orientation_type"])
            type_field.queryset = (
                OrientationType.objects.filter(guild=guild).active().select_related("guild", "equipment")
            )
            type_field.error_messages["invalid_choice"] = "Pick one of this guild's orientations."
            types = list(type_field.queryset)
            self.has_types = bool(types)
            if types:
                type_field.initial = types[0].pk
            # The guild page's picker drives its amount input (#636): Alpine shows it for a
            # sliding scale type and refills it with that type's suggestion.
            type_field.widget.attrs["x-model"] = "typePk"
            self.donation_suggestions = {str(t.pk): t.donation_suggested_dollars for t in types if t.is_donation}
            self.prices = {str(t.pk): t.price_at(None, is_new=t.pk in new_type_ids) for t in types}

    #: Sliding scale types' suggestions by type pk ("" for none), for the guild page's picker.
    donation_suggestions: dict[str, str] = {}
    #: What a custom time of each type costs this member, by type pk, for the guild page's picker.
    prices: dict[str, OrientationPrice] = {}

    @property
    def donation_suggestions_json(self) -> str:
        """:attr:`donation_suggestions` as JSON for the picker's Alpine state."""
        return json.dumps(self.donation_suggestions)

    @property
    def quotes_json(self) -> str:
        """Each type's quote as JSON for the picker's Alpine state: the form posts the picked one's."""
        return json.dumps({pk: price.quote for pk, price in self.prices.items()})

    @property
    def first_prices(self) -> dict[str, OrientationPrice]:
        """The :attr:`prices` that are a first orientation discount, whose line the form shows when picked."""
        return {pk: price for pk, price in self.prices.items() if price.is_first_discount}

    def clean_starts_at(self) -> Any:
        starts = self.cleaned_data["starts_at"]
        if starts <= timezone.now():
            raise forms.ValidationError("Pick a time in the future.")
        return starts


class OrientationChangeForm(forms.Form):
    """The member's Change Time picker (#1738): one of the open times their booking may move to.

    The choices are :func:`membership.orientations.open_change_times`, read fresh for the
    booking, so a posted value that is no longer offered (taken, passed, made up) is refused
    here, and ``cleaned_data["target"]`` is the :class:`~membership.models.ChangeTarget` the
    service takes, checked again under its locks.
    """

    time = forms.ChoiceField(label="New time", widget=forms.RadioSelect, help_text="Your current time is left out.")

    def __init__(self, *args: Any, booking: OrientationBooking, **kwargs: Any) -> None:
        from membership.orientations import open_change_times

        super().__init__(*args, **kwargs)
        #: Whether open times were left out because they cost differently (#1856): the picker says so.
        self.options, self.others_cost_differently = open_change_times(booking)
        self._by_value = {option.value: option for option in self.options}
        time_field = cast(forms.ChoiceField, self.fields["time"])
        time_field.choices = [(option.value, option.value) for option in self.options]

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        # A refused choice never reaches cleaned_data, so there is nothing to look up.
        if "time" in cleaned:
            cleaned["target"] = self._by_value[cleaned["time"]].target
        return cleaned


class OrientationMoveForm(forms.Form):
    """Move a booking to another time (#853): a date, a half hour start, how it moves, and a message.

    The start is a half hour ``<select>`` (Rule 20) beside a date input; ``clean`` joins them
    in the site timezone as ``cleaned_data["starts_at"]`` and refuses a time already past.
    ``mode`` is the leader's pick between moving it now and asking the member first, a radio
    pair with no default so the choice is always deliberate. ``booking`` seeds the date and
    start from its current time; each Bookings tab row passes its own ``auto_id``.
    """

    MOVE_NOW = "now"
    ASK_FIRST = "ask"

    date = forms.DateField(
        label="New date",
        widget=forms.DateInput(
            # Rule 14: the whole field opens the picker; .pl-slot-date fixes the icon on the dark theme.
            attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
        ),
        error_messages={"required": "Pick a date.", "invalid": "Pick a date."},
    )
    start_time = forms.ChoiceField(
        choices=half_hour_time_choices(required=True),
        label="New start time",
        error_messages={"required": "Pick a start time.", "invalid_choice": "Pick a start time from the list."},
    )
    mode = forms.ChoiceField(
        choices=[(MOVE_NOW, "Move it now"), (ASK_FIRST, "Ask the member first")],
        widget=forms.RadioSelect,
        label="How to move it",
        help_text="Move it now confirms the new time and emails the member. Asking first keeps their time until they accept.",
        error_messages={
            "required": "Pick Move it now or Ask the member first.",
            "invalid_choice": "Pick Move it now or Ask the member first.",
        },
    )

    message = forms.CharField(
        required=False,
        label="Message to the member (optional)",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Posted to the booking's messages and included in the email about the new time.",
    )

    def __init__(self, *args: Any, booking: OrientationBooking | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if booking is not None:
            current = timezone.localtime(booking.slot.starts_at)
            self.fields["date"].initial = current.date()
            value = current.strftime("%H:%M")
            if value in {choice for choice, _label in half_hour_time_choices(required=True)}:
                self.fields["start_time"].initial = value

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        day = cleaned.get("date")
        start = cleaned.get("start_time")
        if day is None or not start:
            return cleaned
        starts_at = timezone.make_aware(datetime.combine(day, _parse_time_choice(start)))
        if starts_at <= timezone.now():
            self.add_error("date", "Pick a time in the future.")
            return cleaned
        cleaned["starts_at"] = starts_at
        return cleaned

    @property
    def asks_member_first(self) -> bool:
        """Whether the leader picked Ask the member first (read after ``is_valid``)."""
        return self.cleaned_data["mode"] == self.ASK_FIRST

    def error_summary(self) -> str:
        """Every error as one friendly sentence run, for the message the view redirects with."""
        return " ".join(str(message) for messages in self.errors.values() for message in messages)


class OrientationAmountForm(forms.Form):
    """The amount a member enters to book on a sliding scale (#636), on all three roads.

    One field, parsed the same way for a posted slot, a block time and a custom time. It
    only reads the number: whether that amount is allowed is the price's call
    (:meth:`~membership.orientation_pricing.OrientationPrice.charge_cents`), and a fixed
    price ignores it.
    """

    amount = forms.DecimalField(
        max_digits=7,
        decimal_places=2,
        required=False,
        label="Your amount ($)",
        widget=forms.NumberInput(attrs={"min": "0", "max": "500", "step": "0.01", "inputmode": "decimal"}),
    )

    def __init__(
        self,
        *args: Any,
        price: OrientationPrice | None = None,
        follows_picker: bool = False,
        **kwargs: Any,
    ) -> None:
        """``price`` prefills the suggestion and its hint; ``follows_picker`` binds
        the input to the guild page's type picker instead (Alpine's ``amount``)."""
        super().__init__(*args, **kwargs)
        if follows_picker:
            self.fields["amount"].widget.attrs["x-model"] = "amount"
        if price is not None:
            self.fields["amount"].initial = price.suggested_dollars
            self.fields["amount"].help_text = price.amount_hint

    def amount_cents(self) -> int | None:
        """The entered amount in cents, or ``None`` when it was left blank.

        Raises:
            OrientationError: When the amount is not a dollar figure.
        """
        if not self.is_valid():
            raise OrientationError("Enter the amount in dollars, like 10 or 12.50.")
        amount = self.cleaned_data["amount"]
        return None if amount is None else int(amount * 100)


class OrientationSlotChoiceField(forms.ModelChoiceField):
    """Slot dropdown: "Bench Basics, Sat Jan 3, 1:00 PM, Wood Shop", with seats held by checkouts in progress.

    The time is the makerspace's own and comes before the owner, so a phone's narrow box still shows it.
    Without this a lead sees a slot mysteriously full: holds consume seats but
    never appear in ``active()`` queries. Prefers the ``hold_count`` annotation
    (``with_pending_hold_count``); falls back to the per-row property.
    """

    def label_from_instance(self, obj: Any) -> str:
        holds = getattr(obj, "hold_count", None)
        if holds is None:
            holds = obj.pending_hold_count
        when = date_format(timezone.localtime(obj.starts_at), "D M j, g:i A")
        label = f"{obj.orientation_type.name}, {when}, {obj.orientation_type.owner_name}"
        if not holds:
            return label
        noun = "seat" if holds == 1 else "seats"
        return f"{label}, {holds} {noun} held by a checkout in progress"


class OrientationAddMemberForm(forms.Form):
    """Staff add someone to an orientation slot from the Bookings tab's Add a Member window.

    ``who`` is the window's switch: Someone on File picks an active member from the house member
    picker (``inquiryMemberPicker``), Someone New takes a visitor's name and email (#1893). Only the
    chosen side is required or checked; what was typed on the other is kept and ignored.

    The upcoming members come first in the list (#1895): picking one who waits for an orientation ties
    their membership to the booking. Someone New never does, whoever the email turns out to belong to.
    """

    ON_FILE = "file"
    NEW = "new"
    MEMBER_LIST_ID = "orientation-add-people"
    PICK_SOMEONE = "Pick a person from the list."

    name = forms.CharField(
        label="Name",
        max_length=150,
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
        error_messages={"required": "Enter their name."},
    )
    email = forms.EmailField(
        label="Email",
        # The new account's username, which holds 150 characters.
        max_length=150,
        widget=forms.EmailInput(attrs={"autocomplete": "off"}),
        error_messages={"required": "Enter their email.", "invalid": "Enter a valid email address."},
    )
    slot = OrientationSlotChoiceField(
        queryset=OrientationSlot.objects.none(),
        label="Slot",
        empty_label="Pick a time",
        error_messages={"required": "Pick a time.", "invalid_choice": "That time isn't open to you. Pick another."},
    )

    def __init__(
        self,
        *args: Any,
        slot_queryset: Any = None,
        member_pk: int | None = None,
        shows_every_email: bool = False,
        **kwargs: Any,
    ) -> None:
        """``member_pk`` starts that member picked (#1889). ``shows_every_email`` lets the search match an
        address its member keeps private, for the admins who may see it."""
        from hub.cubby_forms import member_picker_field
        from hub.views import _primary_email_prefetch

        super().__init__(*args, **kwargs)
        self._sees_every_email = shows_every_email
        person = member_picker_field(self.MEMBER_LIST_ID)
        person.label = "Person"
        person.widget.attrs["placeholder"] = "Search a name or email"
        person.error_messages["required"] = self.PICK_SOMEONE
        self.fields["member"] = person
        self.order_fields(["member"])
        self.who = self.NEW if self.is_bound and self.data.get("who") == self.NEW else self.ON_FILE
        self._unused = ("member",) if self.who == self.NEW else ("name", "email")
        for unused in self._unused:
            self.fields[unused].required = False
        if slot_queryset is not None:
            cast(forms.ModelChoiceField, self.fields["slot"]).queryset = slot_queryset
        upcoming = list(Member.objects.upcoming_members().without_hidden())
        upcoming_pks = {member.pk for member in upcoming}
        members = (
            Member.objects.filter(status=Member.Status.ACTIVE)
            .without_hidden()
            .select_related("user")
            .prefetch_related(_primary_email_prefetch("user__emailaddress_set"))
            .order_by("full_legal_name", "pk")
        )

        # Someone the directory leaves out shares no address with other members, whatever their other settings.
        listed = set() if shows_every_email else set(Member.objects.directory_visible().values_list("pk", flat=True))

        def shares_email(member: Member) -> bool:
            return shows_every_email or (member.pk in listed and member.is_public("email"))

        def name_of(member: Member) -> str:
            # An account with no name yet, or whose name is an email kept from this viewer, still needs a row to pick.
            name = (member.staff_label if shares_email(member) else "") or member.label_without_email
            # An upcoming member is on no directory, so only an admin sees or searches their email.
            return f"{name}, {member.primary_email}" if shows_every_email and member.pk in upcoming_pks else name

        labels = member_picker_labels([*upcoming, *members], name_of=name_of)
        self._members_by_label = member_picker_lookup(labels)
        #: (label, what picking them says) for each upcoming member, listed above everyone else.
        self.upcoming_options = [
            (label, self._start_note(member)) for label, member in list(labels.items())[: len(upcoming)]
        ]
        if member_pk is not None:
            self.initial["member"] = next((label for label, member in labels.items() if member.pk == member_pk), "")
        #: (label, the address the search matches as well as the name) for each member in the list.
        self.member_options = [
            (label, member.primary_email if shares_email(member) else "")
            for label, member in list(labels.items())[len(upcoming) :]
        ]

    @staticmethod
    def _start_note(member: Member) -> str:
        """What booking this upcoming member does to their membership, or "" when it does nothing.

        Nothing about their plan, price or how it is paid: a lead reads this too.
        """
        if not member.waits_for_orientation or member.orientation_start.live_booking is not None:
            return ""
        first = without_email(member.greeting_name).split(" ")[0]
        whose = f"{first}'s" if first else "Their"
        return f"{whose} membership starts when this orientation is marked oriented."

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        for unused in self._unused:
            self.errors.pop(unused, None)
        if cleaned.get("member") and self.who == self.ON_FILE:
            picked = self._members_by_label.get(member_picker_key(cleaned["member"]))
            if picked is None:
                self.add_error("member", self.PICK_SOMEONE)
            cleaned["member"] = picked
        return cleaned

    def book(self, *, actor: User) -> str:
        """Book the slot for the person picked or typed (read after ``is_valid``) and email them.

        Returns:
            The sentence naming who was booked, or "" when they could not be: the refusal is then
            on the field it is about.
        """
        from membership import orientations

        slot = self.cleaned_data["slot"]
        try:
            if self.who == self.ON_FILE:
                member = self.cleaned_data["member"]
                # by_staff: a staffer seating a member by hand is not the member booking their
                # own way around an unpaid late fee (#456), so that one guard stands aside.
                booking = orientations.request_orientation(
                    slot, member, by_staff=True, actor=actor, for_membership=True
                )
                starts = " Their membership starts when it is marked oriented." if booking.starts_membership else ""
                name = member.label_for(sees_every_email=self._sees_every_email)
                return f"Added {name}. We emailed them.{starts}"
            added = orientations.request_orientation_by_email(
                slot, name=self.cleaned_data["name"], email=self.cleaned_data["email"], actor=actor
            )
        except SuspendedPersonError as exc:
            self.add_error("email", str(exc))
            return ""
        except OrientationError as exc:
            self.add_error("slot", str(exc))
            return ""
        label = added.booking.member.staff_label
        if added.is_new_person:
            return f"Added {label}. We emailed them."
        return f"That email already belongs to {label}, so we booked them. We emailed them."

    def error_summary(self) -> str:
        """Every error as one sentence run, for a post made without the window."""
        return " ".join(str(message) for messages in self.errors.values() for message in messages)


class OrientationRecordForm(forms.Form):
    """An admin records an orientation a member completed outside the booking flow (issue #465).

    The picker is a text input over a ``<datalist>`` of every orientation type: active ones
    first, labelled as the type prints itself ("<owner> — <name>"), retired ones after with a
    "(retired)" suffix, so two guilds' "Shop Basics" tell apart by owner and last year's
    retired orientation is still recordable as history. The typed label resolves to a type by
    exact, case-insensitive match; anything else is refused rather than guessed. A type the
    member already completed, by booking or by record, is refused with the member's name so
    the page says it beside the field. Saving is silent: no email, no Discord.

    The admin flow passes the member from the URL. The Bookings tab's Record Orientation
    (#630) passes ``member=None``, which adds a Member picker built the same way (a datalist
    of active members, matched exactly), and ``type_queryset``, the types the viewer runs.

    The Bookings tab's form also carries Send a bill and Amount (#1111). Ticked, the
    orientation becomes a billed booking (:func:`billing.orientation_bills.send_bill`)
    instead of a silent record: the amount must be $1 to $500, and the member must have a
    login account and no live booking for the type (``bill_refusal``). ``bill_prices`` is
    the price each type's label prefills Amount with, read by the window's script.
    """

    RETIRED_SUFFIX = " (retired)"

    orientation = forms.CharField(
        label="Orientation",
        max_length=200,
        widget=forms.TextInput(
            attrs={"list": "orientation-type-options", "autocomplete": "off", "placeholder": "Start typing a name"}
        ),
    )
    completed_on = forms.DateField(
        label="Date",
        widget=forms.DateInput(
            # Rule 14: the whole field opens the picker; .pl-slot-date inverts the
            # black picker icon on the dark theme (reset under the light theme).
            attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
        ),
    )
    oriented_by = forms.ModelChoiceField(
        queryset=Member.objects.filter(status=Member.Status.ACTIVE).order_by("full_legal_name"),
        label="Oriented by",
        required=False,
        empty_label="Not recorded",
    )
    note = forms.CharField(label="Note (optional)", max_length=500, required=False)

    def __init__(
        self,
        member: Member | None,
        *args: Any,
        type_queryset: QuerySet[OrientationType] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.member = member
        self.fields["completed_on"].initial = timezone.localdate()
        self.member_options: list[str] = []
        self._members_by_label: dict[str, Member] = {}
        if member is None:
            self._add_member_picker()
            # Guild staff pick from the same people the member picker offers (#614): no hidden accounts.
            cast(forms.ModelChoiceField, self.fields["oriented_by"]).queryset = (
                Member.objects.filter(status=Member.Status.ACTIVE).without_hidden().order_by("full_legal_name")
            )
            self._add_bill_fields()
        self.type_options: list[str] = []
        self._types_by_label: dict[str, OrientationType] = {}
        #: Each type's label, lowercased as the window's script reads it, to the dollars Amount
        #: prefills with: "" for a free type (#1111).
        self.bill_prices: dict[str, str] = {}
        types = (
            (type_queryset if type_queryset is not None else OrientationType.objects.all())
            .select_related("guild", "equipment")
            .order_by("-is_active", "sort_order", "name")
        )
        for orientation_type in types:
            label = str(orientation_type) if orientation_type.is_active else f"{orientation_type}{self.RETIRED_SUFFIX}"
            self.type_options.append(label)
            self._types_by_label[label.casefold()] = orientation_type
            prefill = orientation_type.bill_prefill_cents
            self.bill_prices[label.lower()] = (
                "" if prefill is None else OrientationType.dollars(prefill).removeprefix("$")
            )

    def _add_bill_fields(self) -> None:
        """Send a bill and Amount (#1111), after Note: only on the Bookings tab's form."""
        self.fields["send_bill"] = forms.BooleanField(
            label="Send a bill",
            required=False,
            help_text="Email the member a bill they pay online. They're oriented now either way.",
            widget=forms.CheckboxInput(attrs={"x-model": "sendBill"}),
        )
        # Text, parsed in _clean_bill: an unticked form never reads it, so a stray value there
        # cannot block a plain record.
        self.fields["bill_amount"] = forms.CharField(
            label="Amount ($)",
            required=False,
            max_length=12,
            widget=forms.NumberInput(
                attrs={
                    "x-model": "amount",
                    ":disabled": "!sendBill",
                    "min": "1",
                    "max": "500",
                    "step": "0.01",
                    "inputmode": "decimal",
                    "class": "pl-bookings-record__amount",
                }
            ),
        )

    def _add_member_picker(self) -> None:
        """The Member field: a text input over a datalist of active members, first in the form.

        A member is labelled by their display name; two who share one get their member number
        after it, so the label still names exactly one person.
        """
        self.fields["member"] = forms.CharField(
            label="Member",
            max_length=200,
            widget=forms.TextInput(
                attrs={
                    "list": "orientation-record-member-options",
                    "autocomplete": "off",
                    "placeholder": "Start typing a name",
                }
            ),
        )
        self.order_fields(["member"])
        labels = member_picker_labels(
            Member.objects.filter(status=Member.Status.ACTIVE).without_hidden().order_by("full_legal_name", "pk")
        )
        self.member_options = list(labels)
        self._members_by_label = member_picker_lookup(labels)

    def clean_member(self) -> Member:
        picked = self._members_by_label.get(member_picker_key(self.cleaned_data["member"]))
        if picked is None:
            raise forms.ValidationError("Pick a member from the list.")
        return picked

    def clean_orientation(self) -> OrientationType:
        orientation_type = self._types_by_label.get(self.cleaned_data["orientation"].strip().casefold())
        if orientation_type is None:
            raise forms.ValidationError("Pick an orientation from the list.")
        return orientation_type

    def clean_completed_on(self) -> date:
        """History only: an orientation that has not happened yet is a booking, not a record."""
        completed_on: date = self.cleaned_data["completed_on"]
        if completed_on > timezone.localdate():
            raise forms.ValidationError("Pick today or a day in the past.")
        return completed_on

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        orientation_type = cleaned.get("orientation")
        member = self.member if self.member is not None else cleaned.get("member")
        if (
            member is not None
            and orientation_type is not None
            and orientation_type.pk in member.completed_orientation_type_ids([orientation_type])
        ):
            self.add_error("orientation", f"{member.staff_label} already completed this orientation.")
        elif cleaned.get("send_bill"):
            self._clean_bill(cleaned, member, orientation_type)
        return cleaned

    def _clean_bill(
        self, cleaned: dict[str, Any], member: Member | None, orientation_type: OrientationType | None
    ) -> None:
        """Send a bill's own refusals: a billable amount, who ran it, and a member who can be billed for the type."""
        from billing.orientation_bills import bill_refusal

        raw = (cleaned.get("bill_amount") or "").strip()
        try:
            amount = Decimal(raw) if raw else None
        except InvalidOperation:
            amount = None
            self.add_error("bill_amount", "Enter the amount in dollars, like 40 or 12.50.")
        exponent = amount.normalize().as_tuple().exponent if amount is not None and amount.is_finite() else 0
        if isinstance(exponent, int) and exponent < -2:
            # Whole cents only: a crafted 12.505 is refused rather than billed as 12.50.
            self.add_error("bill_amount", "Enter the amount in dollars, like 40 or 12.50.")
        elif raw == "" or amount is not None:
            cents = None if amount is None or not amount.is_finite() else int(amount * 100)
            try:
                OrientationBooking.ensure_bill_amount(cents)
            except OrientationError as exc:
                self.add_error("bill_amount", str(exc))
            else:
                cleaned["bill_amount_cents"] = cents
        if cleaned.get("oriented_by") is None:
            self.add_error("oriented_by", "Pick who ran the orientation so they get their share.")
        if member is not None and orientation_type is not None:
            refusal = bill_refusal(member, orientation_type)
            if refusal:
                self.add_error("member", refusal)

    @property
    def sends_bill(self) -> bool:
        """Whether this recording sends a bill (read after ``is_valid``)."""
        return bool(self.cleaned_data.get("send_bill"))

    @property
    def bill_amount_cents(self) -> int:
        """The billed amount in cents (read after ``is_valid``, on a form that sends a bill)."""
        cents: int = self.cleaned_data["bill_amount_cents"]
        return cents

    def send_bill(self, *, sent_by: User) -> OrientationBooking:
        """Record the orientation as a billed booking and send the bill (#1111). Never a silent record."""
        from billing.orientation_bills import send_bill

        return send_bill(
            self.recorded_member,
            self.cleaned_data["orientation"],
            completed_on=self.cleaned_data["completed_on"],
            oriented_by=self.cleaned_data["oriented_by"],
            amount_cents=self.bill_amount_cents,
            sent_by=sent_by,
            note=self.cleaned_data["note"],
        )

    @property
    def recorded_member(self) -> Member:
        """Whose orientation this is: the member the form was built for, else the one picked."""
        if self.member is not None:
            return self.member
        picked: Member = self.cleaned_data["member"]
        return picked

    def save(self, *, recorded_by: User) -> OrientationRecord:
        """Write the record and its activity row through the model (silent: no email, no Discord)."""
        return OrientationRecord.record(
            self.recorded_member,
            self.cleaned_data["orientation"],
            completed_on=self.cleaned_data["completed_on"],
            oriented_by=self.cleaned_data["oriented_by"],
            note=self.cleaned_data["note"],
            recorded_by=recorded_by,
        )


class _OrientationTypeChoiceField(forms.ModelChoiceField):
    """A type as Record Orientation labels it: "<owner> — <name>", a retired one with "(retired)" after."""

    def label_from_instance(self, obj: OrientationType) -> str:
        return str(obj) if obj.is_active else f"{obj}{OrientationRecordForm.RETIRED_SUFFIX}"


class MarkOrientedForm(forms.Form):
    """Mark Oriented on the guild page's Members tab (#1735): members oriented at no charge.

    The members arrive as hidden inputs from the tab's row checkboxes or a row menu; the modal
    asks only Orientation, Date and Note. One orientation type for every chosen member, each written through
    :meth:`OrientationRecord.record_many`, which skips anyone who already holds the type.
    ``members`` are the ones the viewer may act on, followers or not
    (:func:`membership.permissions.actionable_members`, #1889), and types the guild's own and its equipment's
    (:func:`membership.guild_roster.guild_orientation_types`), so a crafted POST naming anyone
    or anything else fails the form. Date and Note are Record Orientation's own fields, with
    its rule that a record is history: today or a day in the past.
    """

    members = forms.ModelMultipleChoiceField(
        queryset=Member.objects.none(),
        label="Members",
        help_text="The members ticked on the Members tab, or the one whose Actions menu opened the modal.",
        widget=forms.MultipleHiddenInput,
        error_messages={
            "required": "Tick at least one member.",
            "invalid_choice": "Pick members from the Member Directory or your guild.",
            "invalid_pk_value": "Pick members from the Member Directory or your guild.",
        },
    )
    orientation = _OrientationTypeChoiceField(
        queryset=OrientationType.objects.none(),
        label="Orientation",
        help_text="One of this guild's orientations, or its equipment's.",
        empty_label="Pick an orientation",
        error_messages={"required": "Pick an orientation.", "invalid_choice": "Pick an orientation from the list."},
    )
    completed_on = OrientationRecordForm.base_fields["completed_on"]
    note = OrientationRecordForm.base_fields["note"]

    clean_completed_on = OrientationRecordForm.clean_completed_on

    def __init__(self, guild: Guild, *args: Any, members: QuerySet[Member], **kwargs: Any) -> None:
        from membership.guild_roster import guild_orientation_types

        super().__init__(*args, **kwargs)
        cast(forms.ModelMultipleChoiceField, self.fields["members"]).queryset = members
        types = guild_orientation_types(guild)
        cast(forms.ModelChoiceField, self.fields["orientation"]).queryset = types
        self.fields["completed_on"].initial = timezone.localdate()

    def save(self, *, recorded_by: User) -> OrientationMarking:
        """Write one silent record per ticked member who does not hold the type yet."""
        return OrientationRecord.record_many(
            self.cleaned_data["members"],
            self.cleaned_data["orientation"],
            completed_on=self.cleaned_data["completed_on"],
            note=self.cleaned_data["note"],
            recorded_by=recorded_by,
        )


class OrientationBlockBookingForm(forms.Form):
    """A member books a start time inside an availability block (issue #283).

    The select's choices are the block's live valid starts for the picked type; the
    submitted value is re-validated as a datetime here and then rechecked under the
    block-row lock by the booking service, so a just-taken time fails with friendly copy.
    """

    orientation_type = forms.ModelChoiceField(queryset=OrientationType.objects.none(), widget=forms.HiddenInput())
    starts_at = forms.DateTimeField(
        label="Start time",
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"],
        widget=forms.Select(),
    )
    note = forms.CharField(label="Note (optional)", required=False, widget=forms.Textarea(attrs={"rows": 2}))

    def __init__(
        self,
        *args: Any,
        block: OrientationAvailabilityBlock,
        orientation_type: OrientationType | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        type_field = cast(forms.ModelChoiceField, self.fields["orientation_type"])
        type_field.queryset = OrientationType.objects.filter(guild_id=block.guild_id).active()
        if orientation_type is not None:
            self.fields["orientation_type"].initial = orientation_type.pk
            start_field = self.fields["starts_at"]
            cast(forms.Select, start_field.widget).choices = [
                (
                    timezone.localtime(start).strftime("%Y-%m-%dT%H:%M"),
                    _meeting_time_label(timezone.localtime(start).hour, timezone.localtime(start).minute),
                )
                for start in block.valid_starts_for(orientation_type)
            ]


class GuildLeadForm(forms.Form):
    """Admin-only picker on the Staff tab — sets or replaces ``Guild.guild_lead``.

    Mirrors the ``set_guild_lead`` management command: any member may be chosen, and advisory
    conditions (not Active, no linked user) are surfaced as warnings by ``Guild.assign_lead``,
    never refusals.
    """

    member = forms.ModelChoiceField(queryset=Member.objects.none(), label="New guild lead")

    def __init__(self, *args: Any, member_queryset: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if member_queryset is not None:
            cast(forms.ModelChoiceField, self.fields["member"]).queryset = member_queryset


#: One item of the Guild Staff list as the reorder route names it: a staff row or a heading (#1535).
_STAFF_ORDER_TOKEN = re.compile(r"^(row|heading):\d+$")

#: The refusal of a blank section name on Guild Settings > Staff (#1535).
STAFF_HEADING_BLANK = "Give the section a name."


class GuildStaffHeadingForm(forms.Form):
    """A section heading's name on the Guild Staff card (#1535): any text up to 60 characters, kept as typed."""

    name = forms.CharField(
        label="Name",
        max_length=60,
        help_text="Up to 60 characters. It shows on the Guild Staff card exactly as you type it, at the end of the list; drag it from there.",
        error_messages={"required": STAFF_HEADING_BLANK},
    )


class GuildStaffOrderForm(forms.Form):
    """The new order of a guild's Guild Staff list (#1535), every item as a token in a comma separated list.

    Only the shape is checked here; :meth:`Guild.reorder_staff` checks the list names every item of
    the guild exactly once. Either refusal reads as the same stale list sentence, since both mean
    the page no longer matches the guild.
    """

    order = forms.CharField(error_messages={"required": STAFF_ORDER_STALE})

    def clean_order(self) -> list[str]:
        tokens = self.cleaned_data["order"].split(",")
        if not all(_STAFF_ORDER_TOKEN.match(token) for token in tokens):
            raise forms.ValidationError(STAFF_ORDER_STALE)
        return tokens


class GuildStaffAddForm(forms.Form):
    """Lead/admin/staff assigns a member a guild staff entry — a preset role or a free-text custom title.

    Each entry is *either* one preset role (co-lead/secretary/treasurer/orientor) *or* one custom title
    (e.g. "Studio Technician"), never both. Titles are cosmetic — every staff entry grants the same authority.
    The Class Reviewer switch (#968) is offered only to whoever may set it (``allow_class_reviewer``,
    the lead or an admin); with it on, a role and a title may both be left blank. The rules live in
    :meth:`membership.models.GuildStaffMembership.title_problem`, shared with the member edit page.
    """

    member = forms.ModelChoiceField(queryset=Member.objects.none(), label="Member")
    role = forms.ChoiceField(choices=[], label="Role", required=False)
    custom_title = forms.CharField(
        max_length=60,
        required=False,
        label="…or type a custom title",
        widget=forms.TextInput(attrs={"maxlength": 60, "placeholder": "e.g. Studio Technician"}),
    )
    class_reviewer = forms.BooleanField(
        required=False,
        label="Class Reviewer",
        help_text="Gets this guild's class review requests and can approve its classes.",
    )

    def __init__(
        self,
        *args: Any,
        guild: Guild,
        member_queryset: Any = None,
        allow_co_lead: bool = False,
        allow_class_reviewer: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._guild = guild
        self._allow_co_lead = allow_co_lead
        cast(forms.ChoiceField, self.fields["role"]).choices = staff_role_choices(allow_co_lead=allow_co_lead)
        if member_queryset is not None:
            cast(forms.ModelChoiceField, self.fields["member"]).queryset = member_queryset
        if not allow_class_reviewer:
            del self.fields["class_reviewer"]

    def clean(self) -> dict[str, Any]:
        from membership.models import GuildStaffMembership

        cleaned: dict[str, Any] = super().clean() or {}
        if not self._allow_co_lead and (self.data.get("role") or "") == GuildStaffMembership.Role.CO_LEAD:
            # The submitted value already failed the restricted ChoiceField; replace the generic
            # "not one of the available choices" noise with the actual policy.
            raise forms.ValidationError("Only an admin can add a Co-Lead.")
        cleaned["custom_title"] = (cleaned.get("custom_title") or "").strip()
        cleaned["class_reviewer"] = bool(cleaned.get("class_reviewer"))
        member = cleaned.get("member")
        if member is not None:
            problem = GuildStaffMembership.title_problem(
                self._guild,
                member,
                cleaned.get("role") or "",
                cleaned["custom_title"],
                class_reviewer=cleaned["class_reviewer"],
            )
            if problem:
                raise forms.ValidationError(problem)
        return cleaned


def staff_role_choices(*, allow_co_lead: bool) -> list[tuple[str, str]]:
    """The Role dropdown for a staff form: a blank first, then the presets; Co-Lead only for admins.

    Restricting the choices both hides the option and rejects a forged POST, so the Co-Lead gate
    lives at the form level, not only in the template.
    """
    from membership.models import GuildStaffMembership

    return [
        ("", "Choose a role…"),
        *(
            (value, label)
            for value, label in GuildStaffMembership.Role.choices
            if allow_co_lead or value != GuildStaffMembership.Role.CO_LEAD
        ),
    ]


class MemberGuildStaffForm(forms.Form):
    """The member edit page's Add to a Guild form (#968): one person, any active guild.

    Admin only, so Co-Lead is offered. A guild the person leads takes only Orientor, since the lead
    already holds every staff power (#1884). With only Class Reviewer on,
    :meth:`membership.models.Guild.add_staff` turns it on for a member already on that guild's
    staff, or adds them titled "Class Reviewer".
    """

    guild = forms.ModelChoiceField(queryset=Guild.objects.none(), label="Guild", empty_label="Choose a guild…")
    role = forms.ChoiceField(choices=[], label="Role", required=False)
    custom_title = forms.CharField(
        max_length=60,
        required=False,
        label="…or type a custom title",
        widget=forms.TextInput(attrs={"maxlength": 60, "placeholder": "e.g. Studio Technician"}),
    )
    class_reviewer = forms.BooleanField(
        required=False,
        label="Class Reviewer",
        help_text="Gets the guild's class review requests and can approve its classes.",
    )

    def __init__(self, member: Member, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.member = member
        cast(forms.ModelChoiceField, self.fields["guild"]).queryset = Guild.objects.filter(is_active=True).order_by(
            "name"
        )
        cast(forms.ChoiceField, self.fields["role"]).choices = staff_role_choices(allow_co_lead=True)

    def clean(self) -> dict[str, Any]:
        from membership.models import GuildStaffMembership

        cleaned: dict[str, Any] = super().clean() or {}
        cleaned["custom_title"] = (cleaned.get("custom_title") or "").strip()
        cleaned["class_reviewer"] = bool(cleaned.get("class_reviewer"))
        guild = cleaned.get("guild")
        if guild is not None:
            problem = GuildStaffMembership.title_problem(
                guild,
                self.member,
                cleaned.get("role") or "",
                cleaned["custom_title"],
                class_reviewer=cleaned["class_reviewer"],
            )
            if problem:
                raise forms.ValidationError(problem)
        return cleaned


class GuildStaffTitleForm(forms.Form):
    """Change one staff row's preset role or custom title, from the member edit page (#968). Admin only."""

    role = forms.ChoiceField(choices=[], label="Role", required=False)
    custom_title = forms.CharField(
        max_length=60,
        required=False,
        label="…or type a custom title",
        widget=forms.TextInput(attrs={"maxlength": 60}),
    )

    def __init__(self, staff: GuildStaffMembership, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("initial", {"role": staff.role, "custom_title": staff.custom_title})
        kwargs.setdefault("prefix", f"staff-{staff.pk}")
        super().__init__(*args, **kwargs)
        self.staff = staff
        cast(forms.ChoiceField, self.fields["role"]).choices = staff_role_choices(allow_co_lead=True)

    def clean(self) -> dict[str, Any]:
        from membership.models import GuildStaffMembership

        cleaned: dict[str, Any] = super().clean() or {}
        cleaned["custom_title"] = (cleaned.get("custom_title") or "").strip()
        problem = GuildStaffMembership.title_problem(
            self.staff.guild,
            self.staff.member,
            cleaned.get("role") or "",
            cleaned["custom_title"],
            exclude_pk=self.staff.pk,
        )
        if problem:
            raise forms.ValidationError(problem)
        return cleaned


class _GuildWithLeadChoiceField(forms.ModelChoiceField):
    """A guild picker whose options name the current lead, so replacing one is never a surprise."""

    def label_from_instance(self, obj: Any) -> str:
        if obj.guild_lead is None:
            return f"{obj.name} (no lead)"
        return f"{obj.name} (lead now: {obj.guild_lead.staff_label})"


class MemberGuildLeadForm(forms.Form):
    """The member edit page's Make Guild Lead picker (#968): any active guild this person does not lead.

    Picking one with a lead replaces that lead, as the Staff tab's Replace lead does
    (:meth:`membership.models.Guild.assign_lead`); each option names the lead it would replace.
    """

    guild = _GuildWithLeadChoiceField(queryset=Guild.objects.none(), label="Guild", empty_label="Choose a guild…")

    def __init__(self, member: Member, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        cast(forms.ModelChoiceField, self.fields["guild"]).queryset = (
            Guild.objects.filter(is_active=True)
            .exclude(guild_lead=member)
            .select_related("guild_lead")
            .order_by("name")
        )


class ChannelRadioSelect(forms.RadioSelect):
    """Radio group for the guild-announcement Discord channel picker.

    Renders each :class:`~membership.models.GuildAnnouncement.DiscordChannel` option as a
    radio. A channel whose webhook isn't configured *for this guild* is rendered as a real,
    greyed ``<input disabled>`` carrying a ``data-hint`` attribute so the picker partial can
    show a muted "Not set up yet." next to it. ``NONE`` ("Don't post to Discord") is always
    available. Keeping the disabled state on the widget (not a parallel template map) means
    the browser genuinely disables the input and the form/clean layer and the template read
    from one source of truth (:attr:`configured_channels`).
    """

    DISABLED_HINT = "Not set up yet."

    def __init__(self, *args: Any, configured_channels: set[str] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.configured_channels: set[str] = set(configured_channels or set())

    def create_option(
        self,
        name: str,
        value: Any,
        label: Any,
        selected: bool,
        index: int,
        subindex: int | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        channel = str(getattr(value, "value", value))
        if channel != GuildAnnouncement.DiscordChannel.NONE and channel not in self.configured_channels:
            option["attrs"]["disabled"] = True
            option["attrs"]["data-hint"] = self.DISABLED_HINT
        return option


def _configured_discord_channels(guild: Guild | None, config: SiteConfiguration | None = None) -> set[str]:
    """The set of :class:`GuildAnnouncement.DiscordChannel` values that have a webhook set.

    ``GUILD`` when this guild has its own ``discord_webhook_url``; ``GENERAL`` / ``LEADERSHIP`` /
    ``OFFICERS`` when the makerspace-wide :class:`~core.models.SiteConfiguration` webhooks are set.
    ``NONE`` is always selectable and is deliberately not listed here.

    Pass ``config`` to reuse an already-loaded :class:`~core.models.SiteConfiguration`
    singleton — building one picker per row (the review queue) would otherwise re-load it
    each call.
    """
    channels = GuildAnnouncement.DiscordChannel
    configured: set[str] = set()
    if guild is not None and (guild.discord_webhook_url or "").strip():
        configured.add(channels.GUILD.value)
    if config is None:
        config = SiteConfiguration.load()
    if (config.discord_general_webhook_url or "").strip():
        configured.add(channels.GENERAL.value)
    if (config.discord_leadership_webhook_url or "").strip():
        configured.add(channels.LEADERSHIP.value)
    if (config.discord_officers_webhook_url or "").strip():
        configured.add(channels.OFFICERS.value)
    return configured


def _default_discord_channel(configured: set[str]) -> str:
    """The pre-selected channel: the guild's OWN channel when configured, else "Don't post".

    A guild context never silently pre-selects a shared makerspace channel: a webhook
    less guild once stepped down to #general-chat and a test announcement reached the
    whole server (issue #271). Shared channels stay selectable, just never the default.
    """
    channels = GuildAnnouncement.DiscordChannel
    if channels.GUILD.value in configured:
        return channels.GUILD.value
    return channels.NONE.value


_CHANNEL_UNCONFIGURED_ERROR = "That Discord channel isn’t set up — pick another, or choose “Don’t post to Discord.”"


class GuildAnnouncementForm(forms.ModelForm):
    """Post a news announcement on a guild page.

    The "Also send email" toggle (default ON) chooses whether to also email the guild's
    joined members; the Discord **channel picker** chooses where the single Discord echo
    posts — this guild's own channel, the makerspace-wide #general-chat / #leadership, or
    "Don't post to Discord." ``GuildAnnouncement.notify_members`` reads the saved values;
    the in-app bell always fires.
    """

    class Meta:
        model = GuildAnnouncement
        fields = ["title", "body", "expires_at", "send_email", "discord_channel"]
        widgets = {
            "body": forms.Textarea(attrs={"rows": 4}),
            "expires_at": forms.DateInput(attrs={"type": "date"}),
            "discord_channel": ChannelRadioSelect,
        }
        labels = {
            "expires_at": "Hide after (optional)",
            "send_email": "Also send email",
            "discord_channel": "Post to Discord channel",
        }
        help_texts = {"expires_at": "Leave blank to keep it up indefinitely."}

    def __init__(self, *args: Any, guild: Guild, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Not strictly required at the field level: this same ModelForm backs the edit
        # modal, which renders only title/body/expires_at — an omitted channel there must
        # leave the saved choice untouched (Django keeps the model default/existing value
        # when a defaulted field is omitted from the data), exactly like ``send_email``.
        self.fields["discord_channel"].required = False
        configured = _configured_discord_channels(guild)
        widget = cast(ChannelRadioSelect, self.fields["discord_channel"].widget)
        widget.configured_channels = configured
        if not self.is_bound and not (self.instance and self.instance.pk):
            self.fields["discord_channel"].initial = _default_discord_channel(configured)

    def clean_discord_channel(self) -> str:
        channel = cast(str, self.cleaned_data.get("discord_channel") or "")
        if not channel:
            return ""  # omitted (edit form) → the model default / existing value stands
        widget = cast(ChannelRadioSelect, self.fields["discord_channel"].widget)
        if channel != GuildAnnouncement.DiscordChannel.NONE and channel not in widget.configured_channels:
            raise forms.ValidationError(_CHANNEL_UNCONFIGURED_ERROR)
        return channel


class GuildReservationsSettingsForm(forms.ModelForm):
    """Guild-lead toggle for the guild page's Reservations tab (#502).

    A single boolean on :class:`~membership.models.Guild`, rendered as a toggle on the
    Reservations tab of the guild editor. The tab shows while it is on and the guild owns an
    active item (:meth:`~membership.models.EquipmentQuerySet.on_guild_page`).
    """

    class Meta:
        model = Guild
        fields = ["show_reservations_tab"]
        labels = {"show_reservations_tab": "Show a Reservations tab on the guild page"}


class GuildTeachersSettingsForm(forms.ModelForm):
    """The Teachers tab's switch and message on the guild editor (#1677).

    "Only approved teachers can teach for this guild" and what a member who is not approved
    sees on the guild page's Teach a Class button. A cleared message falls back to the default
    sentence (:attr:`Guild.teacher_request_text`).
    """

    teacher_request_message = forms.CharField(
        required=False,
        max_length=500,
        label="Message for members who are not approved",
        help_text="Shown when someone not approved clicks Teach a Class on the guild page.",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    class Meta:
        model = Guild
        fields = ["teachers_approved_only", "teacher_request_message"]
        labels = {"teachers_approved_only": "Only approved teachers can teach for this guild"}


class GuildApprovedTeacherAddForm(forms.Form):
    """Adds one member to a guild's approved teachers list (#1677), from the Teachers tab.

    Offers active members who are not already on the list. Adding sends nothing.
    """

    member = forms.ModelChoiceField(queryset=Member.objects.none(), label="Member")

    def __init__(self, *args: Any, guild: Guild, **kwargs: Any) -> None:
        # Its own ids: the Staff tab's add form on the same page already has an id_member.
        kwargs.setdefault("auto_id", "id_teacher_%s")
        super().__init__(*args, **kwargs)
        self.guild = guild
        cast(forms.ModelChoiceField, self.fields["member"]).queryset = (
            Member.objects.filter(status=Member.Status.ACTIVE)
            .without_hidden()
            .exclude(pk__in=guild.approved_teachers.values("pk"))
            .order_by("full_legal_name")
        )

    def save(self, *, by: User | None) -> Member:
        """Put the chosen member on the guild's list (:meth:`Guild.approve_teacher`) and return them."""
        member: Member = self.cleaned_data["member"]
        self.guild.approve_teacher(member, by=by)
        return member


class GuildVisibilityForm(forms.ModelForm):
    """Admin-only switches for a guild: Visible to members and New Guild (#1086).

    Two booleans on :class:`~membership.models.Guild`, rendered as toggles on the guild
    editor's Basic tab and on each row of Admin Tools > Guilds, both posting this whole form
    to ``guild_visibility_save``. Turning Visible off sets ``is_active=False``, which removes
    the guild from the sidebar, the guild directory, the community calendar, and voting, but
    the guild page and its settings page stay reachable by direct link, so an admin can turn
    it back on. New Guild only adds a badge; it changes nothing about voting. Save is
    gated to an effective admin in the view; a guild lead never sees or reaches these.
    """

    class Meta:
        model = Guild
        fields = ["is_active", "is_new_guild"]
        labels = {"is_active": "Visible to members", "is_new_guild": "New Guild"}
        help_texts = {
            "is_active": (
                "When off, this guild is hidden from the sidebar, the guild directory, the "
                "Calendar, and voting. Its guild page and this settings page stay "
                "reachable by direct link, so an admin can turn it back on."
            ),
            "is_new_guild": (
                "Shows a gold New Guild badge on the guild page, its directory card and its "
                "sidebar row, inviting members to help shape a new guild. It does not change voting. "
                "Turn it off when the guild graduates."
            ),
        }

    def save(self, commit: bool = True) -> Guild:
        """Save the switches; hiding or showing the guild brings its leaders' Discord roles in step (#1148)."""
        guild = cast(Guild, super().save(commit=commit))
        if commit and "is_active" in self.changed_data:
            guild.reconcile_leadership_roles()
        return guild

    @classmethod
    def for_row(cls, guild: Guild) -> Self:
        """The form for one row of the Guilds page: ids unique per guild, each switch named for its guild.

        The field names stay plain (``is_active``, ``is_new_guild``) so the row posts to the same
        endpoint as the guild editor; only the ids, the accessible names and the ``form`` attribute
        change, because the page renders one of these per guild.
        """
        form = cls(instance=guild, auto_id=f"id_guild{guild.pk}_%s")
        names = {"is_active": "visible to members", "is_new_guild": "New Guild"}
        for name, label in names.items():
            # A <form> cannot wrap a table row, so each switch joins its row's form by id.
            form.fields[name].widget.attrs.update(
                {"form": cls.row_form_id(guild), "aria-label": f"{guild.name}: {label}"}
            )
        return form

    @staticmethod
    def row_form_id(guild: Guild) -> str:
        """The id of a Guilds page row's ``<form>``, which that row's switches name with ``form=``."""
        return f"guild-row-{guild.pk}"


class PushTestForm(forms.Form):
    """Admin push-test lookup — an email that must resolve to a real account.

    Backs ``/admin/push-test/``: on a valid submit the resolved ``User`` lands in
    ``cleaned_data["user"]`` for the view to inspect or fire a test push at.
    """

    email = forms.EmailField(
        label="Member email",
        help_text="The member to check. Their sign-in email or any linked alias works.",
    )

    def clean(self) -> dict[str, Any]:
        from core.push_admin import resolve_user

        cleaned = cast(dict[str, Any], super().clean())
        email = cleaned.get("email")
        if email:
            user = resolve_user(email)
            if user is None:
                self.add_error("email", "No account found with that email.")
            else:
                cleaned["user"] = user
        return cleaned


def _audience_choices(
    *,
    is_admin: bool,
    offers_leads: bool = False,
    editable_guilds: "Iterable[Guild]",
    editable_classes: "Iterable[ClassOffering]",
    teaching_member: "Member | None",
) -> tuple[list[tuple[str, str]], list[tuple[str, Any]]]:
    """The composer's audience options, flat (for the first choice and checks) and as the menu shows them.

    "site", "leads" and "instructor" for admins, one per editable guild, then Your students:
    My Past Students for a sender who teaches any class (#1042, admins too, as themselves) and one
    "Students in <class>" per class they teach, grouped so an instructor switches between all their
    students and one class's in one place. For anyone but an admin the group leads, so an instructor
    starts on My Past Students, the first choice. ``offers_leads`` adds "leads" for a Council Secretary who is
    not an admin (#1737), after their own guilds and students.
    """
    from membership.models import AnnouncementDraft

    audience = AnnouncementDraft.Audience
    top: list[tuple[str, str]] = []
    if is_admin:
        top += [
            (audience.SITE.value, "Everyone (site-wide)"),
            (audience.LEADS.value, audience.LEADS.label),
            (audience.INSTRUCTORS.value, audience.INSTRUCTORS.label),
        ]
    guilds = [(f"guild:{guild.pk}", guild.name) for guild in editable_guilds]
    students = [(audience.STUDENTS.value, audience.STUDENTS.label)] if teaching_member is not None else []
    students += [(f"class:{offering.pk}", f"Students in {offering.title}") for offering in editable_classes]
    if is_admin:
        flat = [*top, *guilds, *students]
        grouped: list[tuple[str, Any]] = [*top, *guilds, *([("Your students", students)] if students else [])]
    else:
        council = [(audience.LEADS.value, audience.LEADS.label)] if offers_leads else []
        flat = [*students, *guilds, *council]
        grouped = [*([("Your students", students)] if students else []), *guilds, *council]
    return flat, grouped


def split_audience(raw: str) -> "tuple[str, Guild | None, ClassOffering | None]":
    """Split the combined compose audience value into ``(audience, guild, class_offering)``.

    The wizard's single ``<select name="audience">`` carries one value per option —
    ``"site"`` for everyone, ``"leads"`` for every guild lead, ``"instructor"`` for every instructor,
    ``"students"`` for everyone who took a class the sender teaches, ``"guild:<pk>"`` for a guild's members, or ``"class:<pk>"``
    for a class's confirmed roster — so the UI stays one control while the model keeps its
    separate ``audience`` / ``guild`` / ``class_offering`` fields. A ``"guild:<pk>"`` or
    ``"class:<pk>"`` whose pk doesn't resolve returns the audience with a ``None`` target
    (the form / view then reject it). An unrecognized value returns ``("", None, None)``.
    """
    from classes.models import ClassOffering
    from membership.models import AnnouncementDraft

    if raw == AnnouncementDraft.Audience.SITE.value:
        return AnnouncementDraft.Audience.SITE.value, None, None
    if raw in (
        AnnouncementDraft.Audience.LEADS.value,
        AnnouncementDraft.Audience.INSTRUCTORS.value,
        AnnouncementDraft.Audience.STUDENTS.value,
    ):
        return raw, None, None
    if raw.startswith("guild:"):
        pk = raw.split(":", 1)[1]
        guild = Guild.objects.filter(pk=pk).first() if pk.isdigit() else None
        return AnnouncementDraft.Audience.GUILD.value, guild, None
    if raw.startswith("class:"):
        pk = raw.split(":", 1)[1]
        offering = ClassOffering.objects.filter(pk=pk).first() if pk.isdigit() else None
        return AnnouncementDraft.Audience.CLASS.value, None, offering
    return "", None, None


def discord_channel_choices(audience: str) -> list[tuple[str, str]]:
    """The Discord channel radio choices for an audience.

    A guild audience offers its own channel plus the shared ones; a site-wide audience
    drops "Our Guild Channel" (there is no single guild to post to). "Don't post" is
    always present.
    """
    channels = GuildAnnouncement.DiscordChannel
    from membership.models import AnnouncementDraft

    if audience in (AnnouncementDraft.Audience.CLASS.value, AnnouncementDraft.Audience.STUDENTS.value):
        # A class or past students announcement is a direct notice to students — it never posts to
        # Discord, so the picker is absent (the send path ignores the channel for these audiences).
        return []
    if audience == AnnouncementDraft.Audience.GUILD.value:
        return list(channels.choices)
    return [(channel.value, channel.label) for channel in channels if channel != channels.GUILD]


def _member_choice(user: Any) -> tuple[str, str]:
    """One ``("user:<pk>", "<name> · <email>")`` recipient checkbox row for ``user``.

    Named by the member display name (most login accounts carry no name of their own), or the
    email alone when there is no name (#617). Load ``user.member`` with the query.
    """
    return (f"user:{user.pk}", user_label(user))


def _by_label(choices: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``choices`` ordered by their label, case-insensitively: by display name, else by email."""
    return sorted(choices, key=lambda choice: (choice[1].casefold(), choice[0]))


def announcement_recipient_choices(
    audience: str,
    guild: Guild | None,
    offering: Any = None,
    *,
    include_waitlist: bool = False,
    sender: Member | None = None,
) -> list[tuple[str, str]]:
    """The recipient checklist choices for an audience — who gets the bell + push + email.

    A **guild** audience yields one ``("user:<pk>", "<name> · <email>")`` per member (from
    :meth:`Guild.announcement_recipients`, the exact fan-out) followed by one
    ``("custom:<addr>", "<addr>")`` per deduped custom mailing-list address (email-only). A
    **class** audience yields one row per confirmed registrant (plus waitlisted ones when
    ``include_waitlist`` is set): a registrant with a linked account is a ``user:<pk>`` row (bell +
    push + email); an email-only registrant (guest checkout, no account) is a ``custom:<addr>`` row
    (email only). A **past students** audience yields ``sender``'s roster
    (:func:`classes.past_students.past_students`), accounts as ``user:<pk>`` rows and addresses with
    no account as ``custom:<addr>`` rows, ``[]`` with no ``sender``. A **site** audience yields
    ``[]`` — every member, too many to render as a checklist (the recipient card is absent there).
    """
    from membership.models import AnnouncementDraft

    if audience == AnnouncementDraft.Audience.GUILD.value and guild is not None:
        recipients = guild.announcement_recipients()
        member_emails = {(user.email or "").strip().lower() for user, _reason in recipients}
        roster_users = {user.pk: user for user, _reason in recipients}
        # Members saved on the guild's mailing list (#729) are listed by name beside the roster.
        for listed in guild.mailing_list_users():
            roster_users.setdefault(listed.pk, listed)
        choices = _by_label([_member_choice(account) for account in roster_users.values()])
        choices += [(f"custom:{addr}", addr) for addr in guild.mailing_list_emails_deduped(member_emails)]
        return choices
    if audience == AnnouncementDraft.Audience.CLASS.value and offering is not None:
        from classes.models import Registration

        class_choices: list[tuple[str, str]] = []
        seen_emails: set[str] = set()
        for registration in offering.announcement_recipients(include_waitlist=include_waitlist):
            suffix = " (waitlist)" if registration.status == Registration.Status.WAITLISTED else ""
            member = registration.member
            user = member.user if (member is not None and member.user is not None) else None
            if user is not None:
                value, label = _member_choice(user)
                class_choices.append((value, f"{label}{suffix}"))
                continue
            address = (registration.email or "").strip().lower()
            if not address or address in seen_emails:
                continue
            seen_emails.add(address)
            name = f"{registration.first_name} {registration.last_name}".strip()
            display = f"{name} · {registration.email}" if name else registration.email
            class_choices.append((f"custom:{address}", f"{display}{suffix}"))
        return class_choices
    if audience == AnnouncementDraft.Audience.STUDENTS.value and sender is not None:
        from classes.past_students import past_students

        roster = past_students(sender)
        return [_member_choice(user) for user in roster.users] + [
            (f"custom:{address}", label) for address, label in roster.guests
        ]
    return []


def announcement_add_member_choices() -> list[tuple[str, str]]:
    """Every active linked member as ``("user:<pk>", "<name> · <email>")`` — the "add anyone" list.

    Backs the composer's member-search datalist so a sender can add ANY member to the recipient
    set, even one outside the guild/class roster. Members under the ``hide_from_directory``
    override are left out (#614); one already on the audience's roster is still reached.
    """
    from django.contrib.auth.models import User

    members = (
        User.objects.filter(is_active=True, member__isnull=False)
        .exclude(member__hide_from_directory=True)
        .select_related("member")
    )
    return _by_label([_member_choice(user) for user in members])


def _is_email_address(address: str) -> bool:
    """Whether ``address`` passes Django's email validator."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    try:
        validate_email(address)
    except ValidationError:
        return False
    return True


def classify_announcement_additions(tokens: list[str]) -> tuple[list[tuple[str, str, bool]], list[str]]:
    """Vet addresses typed into a guild or class announcement's "Add email addresses" box (#729).

    A typed address that is a member's (alias, notification email or account email, as
    :func:`_accounts_by_address` matches a person) joins as that member, reached in the app too,
    when that member could be picked from the add list; any other valid address joins as email
    only (``custom:<addr>``). Rows come back once each, in order, as ``(value, label, email_only)``,
    with why any token was refused. At most three queries, whatever the number of tokens.
    """
    addresses: list[str] = []
    problems: list[str] = []
    for raw in tokens:
        address = raw.strip().removeprefix("custom:").lower()
        if not _is_email_address(address):
            problems.append(f"{raw.strip()} isn't an email address.")
            continue
        addresses.append(address)
    accounts = _accounts_by_address(addresses)
    rows: list[tuple[str, str, bool]] = []
    for address in dict.fromkeys(addresses):
        user = accounts.get(address)
        if user is not None and user.is_active and not user.member.hide_from_directory:
            value, label = _member_choice(user)
            row = (value, label, False)
        else:
            row = (f"custom:{address}", address, True)
        if row[0] not in {value for value, _label, _email_only in rows}:
            rows.append(row)
    return rows, problems


_SITE_ADD_SEPARATORS = re.compile(r"[\s,;]+")


def split_site_additions(text: str) -> list[str]:
    """The addresses typed into a site announcement's "Add email addresses" box, one per token."""
    return [token for token in _SITE_ADD_SEPARATORS.split(text or "") if token]


def site_addable_member_choices() -> list[tuple[str, str]]:
    """Accounts everyone never reaches, for a site announcement's "Add a member" list.

    A member account with an email whose membership is not active (former, invited, suspended),
    labelled with that status. Active members are left out: everyone, or the "haven't logged in
    yet" toggle, already reaches them.
    """
    from django.contrib.auth.models import User

    users = (
        User.objects.filter(is_active=True, member__isnull=False)
        .exclude(member__status=Member.Status.ACTIVE)
        .exclude(email="")
        .select_related("member")
    )
    choices = []
    for user in users:
        value, label = _member_choice(user)
        choices.append((value, f"{label} ({user.member.get_status_display()})"))
    return _by_label(choices)


def _site_account_row(user: Any, *, include_never_logged_in: bool) -> tuple[str, str, bool] | str:
    """One member account added to a site announcement: its ``(value, label, False)`` row, or why not."""
    if not (user.email or "").strip():
        return f"{user_name_or_email(user)} has no email address."
    if user.member.status == Member.Status.ACTIVE:
        if user.last_login is None and not include_never_logged_in:
            return (
                f"{user.email} hasn't logged in yet. Turn on \"Also include members who haven't "
                'logged in yet" to reach them.'
            )
        return f"{user.email} already gets it."
    if not user.is_active:
        return f"{user.email}'s account is turned off."
    value, label = _member_choice(user)
    return (value, label, False)


def _accounts_by_address(addresses: list[str]) -> dict[str, Any]:
    """``{address: member account}`` for typed addresses, matched the way the app matches a person.

    A verified or unverified alias (allauth ``EmailAddress``, as ``core.email_prefs.user_for_email``
    reads it) wins, then a member's chosen notification email, then the account's own email. Three
    queries, whatever the number of addresses; accounts without a member are left out.
    """
    from allauth.account.models import EmailAddress
    from django.contrib.auth.models import User
    from django.db.models.functions import Lower

    if not addresses:
        return {}
    found: dict[str, Any] = {}
    for user in (
        User.objects.filter(member__isnull=False)
        .select_related("member")
        .annotate(address=Lower("email"))
        .filter(address__in=addresses)
    ):
        found[user.address] = user
    for member in (
        Member.objects.filter(user__isnull=False)
        .select_related("user")
        .annotate(address=Lower("notification_email"))
        .filter(address__in=addresses)
    ):
        found[member.address] = member.user
    for alias in (
        EmailAddress.objects.filter(user__member__isnull=False)
        .select_related("user__member")
        .annotate(address=Lower("email"))
        .filter(address__in=addresses)
    ):
        found[alias.address] = alias.user
    return found


def classify_site_additions(
    tokens: list[str], *, include_never_logged_in: bool
) -> tuple[list[tuple[str, str, bool]], list[str]]:
    """Vet what a sender added to a site announcement: the rows to add, and why any were refused.

    Each token is a ``user:<pk>`` from the member list, a ``custom:<addr>`` row already added, or a
    typed address. A member account that is not active joins as that member (bell, push and
    email); a typed address with no account joins as email only (``custom:<addr>``). An active
    member is refused, since everyone or the toggle already reaches them, so every row is one more
    person and the composer can count each as one. A typed address is matched to its account by
    alias, notification email or account email (:func:`_accounts_by_address`), so a member's other
    address is still that member. Rows come back once each, in order, as
    ``(value, label, email_only)``. At most four queries, whatever the number of tokens.
    """
    from django.contrib.auth.models import User
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    picked: list[tuple[str, str]] = []  # ("user", pk), ("email", address) or ("bad", token), in order
    for raw in tokens:
        token = raw.strip()
        if token.startswith("user:") and token[5:].isascii() and token[5:].isdigit():
            picked.append(("user", token[5:]))
            continue
        address = token.removeprefix("custom:").lower()
        try:
            validate_email(address)
        except ValidationError:
            picked.append(("bad", token))
            continue
        picked.append(("email", address))

    picked_pks = [key for kind, key in picked if kind == "user"]
    by_pk = (
        {
            str(user.pk): user
            for user in User.objects.filter(member__isnull=False, pk__in=picked_pks).select_related("member")
        }
        if picked_pks
        else {}
    )
    by_email = _accounts_by_address([key for kind, key in picked if kind == "email"])

    rows: list[tuple[str, str, bool]] = []
    problems: list[str] = []
    for kind, key in picked:
        if kind == "bad":
            problems.append(f"{key} isn't an email address.")
            continue
        user = (by_pk if kind == "user" else by_email).get(key)
        if user is None and kind == "user":
            problems.append("A member you picked can no longer be added.")
            continue
        row = (
            (f"custom:{key}", key, True)
            if user is None
            else _site_account_row(user, include_never_logged_in=include_never_logged_in)
        )
        if isinstance(row, str):
            problems.append(row)
        elif row[0] not in {value for value, _label, _email_only in rows}:
            rows.append(row)
    return rows, problems


class _RecipientChoiceField(forms.MultipleChoiceField):
    """A multi-select that silently DROPS values no longer in the roster (never errors).

    The roster can change between the wizard render and the submit (a member leaves, a custom
    row is deleted); an unknown value must be dropped, not raised (spec §5). The form's
    :meth:`AnnouncementComposeForm.clean` re-intersects the submission with the live choices.
    """

    def valid_value(self, value: str) -> bool:  # noqa: D102 - see class docstring
        return True


def _featurable_by_pk(teaching_member: Member | None) -> dict[str, ClassOffering]:
    """``{pk: class}`` a sender may feature on a past students email (#1042), ``{}`` for one who teaches nothing."""
    if teaching_member is None:
        return {}
    from classes.past_students import featurable_classes

    return {str(offering.pk): offering for offering in featurable_classes(teaching_member)}


class AnnouncementImageField(forms.ImageField):
    """The composer's one optional image (#1064), refused unless it is a whole image we can re-encode.

    In order, so nothing large is decoded before it is measured: the name must end in one of
    :data:`ANNOUNCEMENT_IMAGE_EXTENSIONS`, the bytes must fit ``MAX_UPLOAD_IMAGE_BYTES``, Pillow must
    open and verify it (Django's own check), the pixels must fit the cap, and then the whole image
    is re-encoded exactly as the save will (:func:`membership.models.reencode_announcement_image`).
    ``verify()`` alone passes a PNG whose chunks carry valid checksums over data that is not an
    image at all; the re-encode does not. Every refusal but the size one is the one plain message,
    :data:`ANNOUNCEMENT_IMAGE_INVALID`, never Django's list of every format Pillow knows.
    """

    default_validators = []

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("error_messages", {"invalid_image": ANNOUNCEMENT_IMAGE_INVALID})
        super().__init__(**kwargs)

    def to_python(self, data: Any) -> Any:
        if not data:
            return super().to_python(data)
        name = (getattr(data, "name", "") or "").lower()
        if name.rsplit(".", 1)[-1] not in ANNOUNCEMENT_IMAGE_EXTENSIONS or "." not in name:
            raise forms.ValidationError(ANNOUNCEMENT_IMAGE_INVALID, code="invalid_image")
        validate_image_size(data)
        upload = cast("UploadedFile", super().to_python(data))
        validate_image_pixels(upload)
        reencode_announcement_image(upload)
        upload.seek(0)
        return upload


def clean_announcement_image(upload: Any) -> Any:
    """Validate a posted announcement image outside the form, as the form's own field would.

    The composer's preview and test build an unsaved draft without binding the whole form, and
    still refuse what Save draft and Send would refuse, with the same words.

    Raises:
        forms.ValidationError: The file is not an image, or it is over a cap.
    """
    return AnnouncementImageField(required=False).clean(upload)


class AnnouncementComposeForm(forms.Form):
    """The compose wizard's single form — audience + message + email + Discord + @mention.

    One combined ``audience`` ``<select>`` value (``site`` / ``guild:<pk>``) is split in
    :meth:`clean` into the model's two fields via :func:`split_audience`, so the UI stays
    one control while the model + DB check constraint stay the source of truth. The
    audience the caller may address is enforced by the choices built in ``__init__`` (a
    non-admin never even sees "site") AND re-checked server-side in the send view. ``body``
    may be blank in a saved draft but is required to *send* — the send path passes
    ``require_body=True`` so ``clean_body`` rejects an empty message. Always sanitized.
    """

    audience = forms.ChoiceField(label="Who is this for?")
    subject = forms.CharField(
        required=False,
        max_length=200,
        label="Subject",
        widget=forms.TextInput(attrs={"maxlength": "200", "autocomplete": "off"}),
        # The placeholder and this hint name the audience's automatic title in __init__.
        help_text="Leave blank to use the automatic title.",
    )
    body = forms.CharField(
        widget=RichTextEditorWidget(attrs={"rows": 10}),
        required=False,
        label="Message",
        help_text="Format with the toolbar — the formatted version goes out by email; "
        "the bell and Discord get a plain-text version.",
    )
    featured_class = forms.ChoiceField(
        required=False,
        label="Feature a class",
        help_text="Optional. The email shows its photo, next date, price and a Register button under your message.",
    )
    push_message = forms.CharField(
        required=False,
        max_length=180,
        label="Push Notification Message",
        widget=forms.Textarea(attrs={"rows": 2, "maxlength": "180"}),
        help_text="Max 180 characters.",
    )
    push_enabled = forms.BooleanField(required=False, initial=True, label="Send push notification")
    send_email = forms.BooleanField(required=False, initial=True, label="Send email")
    discord_enabled = forms.BooleanField(required=False, initial=True, label="Post to Discord")
    mark_as_urgent = forms.BooleanField(
        required=False,
        initial=False,
        label="Mark as urgent",
        help_text="Sends the email as transactional, overriding user email preferences.",
    )
    show_sender = forms.BooleanField(required=False, initial=True, label="Show who it's from")
    include_waitlist = forms.BooleanField(
        required=False,
        initial=False,
        label="Also include the waitlist",
        help_text="Class emails only: send to waitlisted registrants too, not just confirmed ones.",
    )
    include_never_logged_in = forms.BooleanField(
        required=False,
        initial=False,
        label="Also include members who haven't logged in yet",
        help_text="Emails to everyone only: also reach active members who have never logged in.",
    )
    recipients = _RecipientChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Recipients",
    )
    added_recipients = _RecipientChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Added people",
    )
    discord_channel = forms.ChoiceField(required=False, widget=forms.Select, label="Discord channel")
    mention = forms.ChoiceField(
        required=False,
        widget=forms.Select,
        label="Ping",
    )
    discord_post_as_me = forms.BooleanField(required=False, initial=False, label="Post on Discord as me")
    expires_at = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Hide after (optional)",
        help_text="Guild emails only: the day its post leaves your guild page. Leave blank to keep it up.",
    )
    # One optional picture (#1064). The composer draws its own drop zone (_compose_image_field.html);
    # an empty post keeps the draft's saved image, and remove_image takes it off.
    image = AnnouncementImageField(required=False, label="Image (optional)", widget=forms.FileInput)
    remove_image = forms.BooleanField(required=False, widget=forms.HiddenInput)
    # Class emails only (#1724): send now, or at a chosen Pacific time (the site's TIME_ZONE).
    when = forms.ChoiceField(
        required=False,
        choices=[("now", "Send now"), ("schedule", "Schedule")],
        initial="now",
        widget=forms.RadioSelect(attrs={"x-model": "when"}),
        label="When should it go out?",
    )
    #: The line under each When to send choice (components/radio_group.html ``choice_hints``).
    when_hints = {
        "now": "It goes out as soon as you confirm.",
        "schedule": "Pick a day and time. Everyone registered by then gets it.",
    }
    send_at = forms.DateTimeField(
        required=False,
        label="Send on (Pacific time)",
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"],
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local", "onclick": "this.showPicker?.()", "x-model": "sendAt"},
            format="%Y-%m-%dT%H:%M",
        ),
    )

    def __init__(
        self,
        *args: Any,
        is_admin: bool = False,
        offers_leads: bool = False,
        editable_guilds: Any = None,
        editable_classes: Any = None,
        config: SiteConfiguration | None = None,
        require_body: bool = False,
        results_announcement: bool = False,
        draft: AnnouncementDraft | None = None,
        sender_discord_linked: bool = False,
        teaching_member: Member | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        from membership.models import AnnouncementDraft

        # "Post on Discord as me" is offered only to a sender who linked Discord; for anyone else
        # the field is gone, so a crafted POST cannot turn it on and the save stores it off.
        self.offers_discord_post_as_me = sender_discord_linked
        if not sender_discord_linked:
            del self.fields["discord_post_as_me"]

        # Members the draft being saved already holds stay valid even when they have left the
        # "add anyone" list since (#614: a member later hidden is not dropped on the next save).
        saved_users = (draft.recipient_selection or {}).get("users", []) if draft is not None else []
        self._saved_recipient_users = {f"user:{pk}" for pk in saved_users}

        # ``require_body`` is set by the send path — a blank body is fine while drafting but
        # must be rejected before an announcement actually goes out.
        self._require_body = require_body
        # Set when the posted draft is a results announcement, which only ever goes to everyone:
        # a crafted or stale POST retargeting it at a guild or class is refused here.
        self._results_announcement = results_announcement
        self._config = config or SiteConfiguration.load()
        # Audience choices: "site", "leads" and "instructor" (admins only) + one per editable guild +
        # "students" for a sender who teaches any class (#1042, admins too, as themselves) + one per
        # class you teach. ``teaching_member`` is that sender's member, whose roster it reaches.
        self._teaching_member = teaching_member
        choices, grouped = _audience_choices(
            is_admin=is_admin,
            offers_leads=offers_leads,
            editable_guilds=editable_guilds or [],
            editable_classes=editable_classes or [],
            teaching_member=teaching_member,
        )
        self._flat_audience_choices = choices
        cast(forms.ChoiceField, self.fields["audience"]).choices = grouped

        # "Feature a class" (#1042): the sender's published classes with an upcoming session or
        # flexible scheduling, offered on a past students email only (the template shows it there).
        self._featurable = _featurable_by_pk(teaching_member)
        cast(forms.ChoiceField, self.fields["featured_class"]).choices = [("", "No class")] + [
            (pk, offering.title) for pk, offering in self._featurable.items()
        ]

        # The raw audience currently in play (bound data > initial > first choice), split so
        # the Discord picker + target validation are scoped correctly on both GET and POST.
        self.audience_value = self._raw_audience(choices)
        self.current_audience, self.current_guild, self.current_class = split_audience(self.audience_value)

        # The Subject (#1039) is optional: blank, the audience's automatic title stands in, and the
        # placeholder and hint name it. The count refresh re-renders this field on an audience
        # change, so both follow the audience while a typed subject is kept. A results announcement
        # keeps "<cycle> Voting Results" and offers no Subject at all, so a crafted POST cannot retitle it.
        if results_announcement:
            del self.fields["subject"]
        else:
            subject_field = self.fields["subject"]
            subject_field.widget.attrs["placeholder"] = self.automatic_title
            subject_field.help_text = f"Leave blank to use {self.automatic_title}."
            subject_field.widget.attrs.setdefault("x-model", "subject")

        # Recipient checklist (bell + push + email), scoped to the audience (empty for site).
        # Everyone is checked by default; a resumed draft's initial wins. ``add_member_choices``
        # is every member, for the "add anyone" search datalist. For a class, the "also include
        # the waitlist" toggle expands the roster to waitlisted registrants too.
        # Named ``waitlist_included`` (not ``include_waitlist``) so it does not shadow the
        # declared ``include_waitlist`` BooleanField — the field stays reachable as
        # ``form["include_waitlist"]`` for rendering; this is the resolved bool for scoping.
        self.waitlist_included = self._raw_flag("include_waitlist")
        self.never_logged_in_included = self._raw_flag("include_never_logged_in")
        self.recipient_choices = announcement_recipient_choices(
            self.current_audience,
            self.current_guild,
            self.current_class,
            include_waitlist=self.waitlist_included,
            sender=teaching_member,
        )
        self.add_member_choices = announcement_add_member_choices()
        self._addable_users = {value for value, _label in self.add_member_choices}
        recipient_field = cast(_RecipientChoiceField, self.fields["recipients"])
        recipient_field.choices = self.recipient_choices
        if not self.is_bound and "recipients" not in self.initial:
            recipient_field.initial = [value for value, _label in self.recipient_choices]
        recipient_field.widget.attrs.setdefault("class", "pl-recipient-checklist__box")
        self.added_member_rows = self._added_member_rows()
        # The "Add people" list (#729): every member not already listed above.
        listed = {value for value, _label in self.recipient_choices} | {value for value, _l in self.added_member_rows}
        self.add_people_choices = [choice for choice in self.add_member_choices if choice[0] not in listed]

        # A site announcement's added people (admins only, as the site audience is): the "Add a
        # member" list, and the rows already added, vetted as the add endpoint vets them.
        self.site_add_member_choices: list[tuple[str, str]] = []
        self.site_added_rows: list[tuple[str, str, bool]] = []
        if is_admin:
            self.site_add_member_choices = site_addable_member_choices()
            self.site_added_rows, _refused = classify_site_additions(
                self._raw_added(), include_never_logged_in=self.never_logged_in_included
            )

        # Discord channel: a plain dropdown of the CONFIGURED channels (+ "Don't post"), with the
        # guild's own channel shown by its real #name when the sync command has fetched it.
        self._configured_channels = _configured_discord_channels(self.current_guild, self._config)
        channel_field = cast(forms.ChoiceField, self.fields["discord_channel"])
        channel_field.choices = self._discord_channel_dropdown_choices()

        # @mention picker. A guild whose Discord roles are configured can ping its own role(s)
        # — labeled "@<Guild>", the recommended default — alongside @here / @everyone / no ping.
        # Site announcements and role-less guilds default to NO ping: @everyone stays available
        # but must be an explicit choice (a webhook-less guild once defaulted to @everyone in
        # #general-chat and pinged the whole makerspace, issue #271). (Glass pings both of its
        # roles, since discord_role_ids holds every configured role for the guild.)
        mention_choices = [
            (AnnouncementDraft.Mention.EVERYONE.value, "@everyone"),
            (AnnouncementDraft.Mention.HERE.value, AnnouncementDraft.Mention.HERE.label),
        ]
        default_mention = AnnouncementDraft.Mention.NONE.value
        if self.current_guild is not None and self.current_guild.discord_role_ids:
            mention_choices.append((AnnouncementDraft.Mention.ROLE.value, f"@{self.current_guild.name}"))
            default_mention = AnnouncementDraft.Mention.ROLE.value
        mention_choices.append((AnnouncementDraft.Mention.NONE.value, AnnouncementDraft.Mention.NONE.label))
        cast(forms.ChoiceField, self.fields["mention"]).choices = mention_choices

        if not self.is_bound:
            channel_field.initial = self._default_dropdown_channel()
            self.fields["mention"].initial = default_mention

        # Alpine bindings for the two-phase composer (compose <-> preview). The URL-bearing hx-get
        # on the audience select is added at render time (the form must not reverse URLs). The
        # @click opens the native date picker from the whole field (FRONTEND Rule 14).
        self.fields["audience"].widget.attrs.setdefault("x-model", "audience")
        self.fields["push_enabled"].widget.attrs.setdefault("x-model", "pushOn")
        self.fields["send_email"].widget.attrs.setdefault("x-model", "emailOn")
        self.fields["discord_enabled"].widget.attrs.setdefault("x-model", "discordOn")
        self.fields["mark_as_urgent"].widget.attrs.setdefault("x-model", "urgentOn")
        self.fields["include_waitlist"].widget.attrs.setdefault("x-model", "includeWaitlist")
        self.fields["mention"].widget.attrs.setdefault("x-model", "mention")
        channel_field.widget.attrs.setdefault("x-model", "discordChannel")
        if sender_discord_linked:
            # The Discord Preview card follows the switch: it shows the sender's name while it is on.
            self.fields["discord_post_as_me"].widget.attrs.setdefault(
                "@change", "$refs.refreshPreview && $refs.refreshPreview.click()"
            )
        self.fields["expires_at"].widget.attrs.setdefault(
            "@click", "try { $event.currentTarget.showPicker() } catch (e) {}"
        )

    @property
    def automatic_title(self) -> str:
        """The title the audience in play gets with Subject blank, without the "Urgent: " lead (#1039).

        The Subject field's placeholder, and what its hint names. Read from the model so the
        composer and the send can never word it differently.
        """
        from membership.models import AnnouncementDraft

        return AnnouncementDraft(
            audience=self.current_audience or AnnouncementDraft.Audience.SITE.value,
            guild=self.current_guild,
            class_offering=self.current_class,
        ).automatic_title

    def _raw_audience(self, choices: list[tuple[str, str]]) -> str:
        """The combined audience value to scope by: bound data, else initial, else first choice."""
        if self.is_bound:
            return (self.data.get("audience") or "").strip()
        initial = self.initial.get("audience")
        if initial:
            return str(initial)
        return choices[0][0] if choices else ""

    def _addable_off_roster(self, value: str) -> bool:
        """Whether a ``user:<pk>`` off the roster may be kept: on the "add anyone" list, or already saved.

        Never on a past students announcement, which reaches only people who took the sender's
        classes (#1042): its checklist can be narrowed, not added to.
        """
        from membership.models import AnnouncementDraft

        if self.current_audience == AnnouncementDraft.Audience.STUDENTS.value:
            return False
        return value in self._addable_users or value in self._saved_recipient_users

    def _added_member_rows(self) -> list[tuple[str, str]]:
        """The checked people added from "Add people" who are not on the roster, as ``(value, label)``.

        A resumed draft (its saved selection is the initial) or a re-rendered POST shows them
        again in the added area, so the next save keeps them (#620). Only someone the save
        would keep is shown: a member on the "add anyone" list or already saved on the draft,
        then any typed address (#729), labelled email only.
        """
        from django.contrib.auth.models import User

        if self.is_bound:
            field = self.fields["recipients"]
            selected = field.widget.value_from_datadict(self.data, self.files, self.add_prefix("recipients")) or []
        else:
            selected = self.initial.get("recipients") or []
        roster = {value for value, _label in self.recipient_choices}
        values = [value for value in dict.fromkeys(str(value) for value in selected) if value not in roster]
        wanted = [
            value
            for value in values
            if value.startswith("user:") and value[5:].isdigit() and self._addable_off_roster(value)
        ]
        rows: list[tuple[str, str]] = []
        if wanted:
            users = User.objects.filter(pk__in=[int(value[5:]) for value in wanted]).select_related("member")
            rows = _by_label([_member_choice(user) for user in users])
        return rows + [(value, f"{value[7:]} (email only)") for value in values if self._addable_address(value, roster)]

    def _addable_address(self, value: str, roster: set[str]) -> bool:
        """Whether a ``custom:<addr>`` off the roster may be kept: a valid address on a guild or class (#729)."""
        from membership.models import AnnouncementDraft

        return (
            value.startswith("custom:")
            and value not in roster
            and value == value.lower()
            and self.current_audience
            in (AnnouncementDraft.Audience.GUILD.value, AnnouncementDraft.Audience.CLASS.value)
            and _is_email_address(value[7:])
        )

    def _raw_added(self) -> list[str]:
        """The added people's row values (``user:<pk>`` / ``custom:<addr>``): bound data, else initial."""
        if self.is_bound:
            field = self.fields["added_recipients"]
            return list(
                field.widget.value_from_datadict(self.data, self.files, self.add_prefix("added_recipients")) or []
            )
        return list(self.initial.get("added_recipients") or [])

    def _raw_flag(self, name: str) -> bool:
        """A recipient toggle's state (the waitlist, members who never logged in): bound data, else
        initial (default off).

        Read the same way as the audience so the recipient checklist and count are built correctly
        on the first GET, on the HTMX re-render when the toggle flips, and on the send POST.
        """
        if self.is_bound:
            return bool(self.data.get(name))
        return bool(self.initial.get(name))

    def clean_discord_channel(self) -> str:
        channel = cast(str, self.cleaned_data.get("discord_channel") or "")
        if not channel:
            return GuildAnnouncement.DiscordChannel.NONE.value
        if channel != GuildAnnouncement.DiscordChannel.NONE and channel not in self._configured_channels:
            raise forms.ValidationError(_CHANNEL_UNCONFIGURED_ERROR)
        return channel

    def _discord_channel_dropdown_choices(self) -> list[tuple[str, str]]:
        """The Discord channel dropdown options: configured channels + "Don't post".

        Only channels that are actually configured (a webhook set) appear, so the dropdown never
        offers a dead option. The guild's own channel is relabeled with its real ``#name`` when
        the ``sync_guild_discord_channels`` command has fetched it (else a generic fallback).
        """
        channels = GuildAnnouncement.DiscordChannel
        result: list[tuple[str, str]] = []
        for value, label in discord_channel_choices(self.current_audience):
            if value == channels.NONE.value:
                continue
            if value not in self._configured_channels:
                continue
            if value == channels.GUILD.value and self.current_guild is not None:
                label = self.current_guild.announcement_channel_label
            result.append((value, label))
        result.append((channels.NONE.value, channels.NONE.label))
        return result

    def _default_dropdown_channel(self) -> str:
        """Preselect the guild's OWN channel when configured, else "Don't post".

        A guild audience never silently preselects a shared site wide channel: a
        webhook less guild once defaulted to #general-chat and a test announcement
        reached the whole makerspace (issue #271). Site announcements keep the first
        configured shared channel, since posting site wide is their whole point.
        """
        channels = GuildAnnouncement.DiscordChannel
        if self.current_guild is not None:
            if channels.GUILD.value in self._configured_channels:
                return channels.GUILD.value
            return channels.NONE.value
        for value, _label in self._discord_channel_dropdown_choices():
            if value != channels.NONE.value:
                return value
        return channels.NONE.value

    def clean_body(self) -> str:
        # Blank allowed while drafting; required (and always sanitized) when sending.
        body = clean_rich_html(self.cleaned_data.get("body") or "")
        if self._require_body and not body:
            raise forms.ValidationError("Add a message before sending.")
        return body

    def clean(self) -> dict[str, Any]:
        from membership.models import AnnouncementDraft

        cleaned = cast(dict[str, Any], super().clean())
        audience, guild, offering = split_audience(cleaned.get("audience") or "")
        if not audience:
            raise forms.ValidationError("Choose who this email is for.")
        cleaned["audience"] = audience
        cleaned["guild"] = guild
        cleaned["class_offering"] = offering
        if audience == AnnouncementDraft.Audience.GUILD.value and guild is None:
            self.add_error("audience", "Choose a guild for this email.")
        if audience == AnnouncementDraft.Audience.CLASS.value and offering is None:
            self.add_error("audience", "Choose a class for this email.")
        if self._results_announcement and audience != AnnouncementDraft.Audience.SITE.value:
            # Not an "audience" field error: a results draft's audience is locked (hidden), so a
            # field error would never show. The composer renders non-field errors at the top.
            from membership.models import RESULTS_ANNOUNCEMENT_AUDIENCE_ERROR

            self.add_error(None, RESULTS_ANNOUNCEMENT_AUDIENCE_ERROR)
        cleaned["mention"] = cleaned.get("mention") or AnnouncementDraft.Mention.NONE.value
        cleaned["push_enabled"] = bool(cleaned.get("push_enabled"))
        cleaned["send_email"] = bool(cleaned.get("send_email"))
        cleaned["discord_enabled"] = bool(cleaned.get("discord_enabled"))
        cleaned["show_sender"] = bool(cleaned.get("show_sender"))
        cleaned["include_waitlist"] = bool(cleaned.get("include_waitlist"))
        # Only a site announcement widens to members who never logged in; a guild or class
        # audience has its own roster, so a stale toggle left on from "Everyone" is dropped.
        cleaned["include_never_logged_in"] = audience == AnnouncementDraft.Audience.SITE.value and bool(
            cleaned.get("include_never_logged_in")
        )
        cleaned["recipient_selection"] = self._clean_recipients(cleaned, audience)
        cleaned["added_recipients"] = self._clean_added(audience)
        cleaned["send_at"] = self._clean_send_at(cleaned, audience)
        # The choice field has already refused a class not on the sender's list; any other audience
        # features none, whatever was left chosen before the audience changed.
        chosen_class = cleaned.get("featured_class") or ""
        cleaned["featured_class"] = (
            self._featurable[chosen_class]
            if chosen_class and audience == AnnouncementDraft.Audience.STUDENTS.value
            else None
        )
        return cleaned

    def _clean_send_at(self, cleaned: dict[str, Any], audience: str) -> Any:
        """The time a Schedule asks for, or ``None`` for Send now (#1724).

        Only a class email schedules; any other audience, or Send now, answers ``None`` whatever
        time was left in the field. Schedule with no time, or one less than
        :data:`membership.models.SCHEDULE_MIN_LEAD` away, is a field error.
        """
        from membership.models import SCHEDULE_MIN_LEAD, AnnouncementDraft

        if audience != AnnouncementDraft.Audience.CLASS.value or cleaned.get("when") != "schedule":
            return None
        send_at = cleaned.get("send_at")
        if send_at is None:
            if "send_at" not in self.errors:
                self.add_error("send_at", "Pick the date and time it should go out.")
            return None
        if send_at < timezone.now() + SCHEDULE_MIN_LEAD:
            self.add_error("send_at", "Pick a time at least 5 minutes from now, or send it now.")
            return None
        return send_at

    def _clean_added(self, audience: str) -> dict[str, list[Any]]:
        """The added people to store, ``{"users": [pk, ...], "custom": ["addr", ...]}``, or ``{}``.

        Only a site announcement adds people; the rows were vetted again in ``__init__``, never
        taken from the post as they came, so an active member or a bad address is never stored.
        """
        from membership.models import AnnouncementDraft

        if audience != AnnouncementDraft.Audience.SITE.value or not self.site_added_rows:
            return {}
        return {
            "users": [int(value[5:]) for value, _label, email_only in self.site_added_rows if not email_only],
            "custom": [value[7:] for value, _label, email_only in self.site_added_rows if email_only],
        }

    @property
    def allows_add_people(self) -> bool:
        """Whether the checklist offers "Add people" (#729): a guild or class announcement."""
        from membership.models import AnnouncementDraft

        return self.current_audience in (AnnouncementDraft.Audience.GUILD.value, AnnouncementDraft.Audience.CLASS.value)

    @property
    def saves_added_people(self) -> bool:
        """Whether sending saves the added people to a mailing list (#729): a guild announcement only."""
        from membership.models import AnnouncementDraft

        return self.current_audience == AnnouncementDraft.Audience.GUILD.value and self.current_guild is not None

    @property
    def has_email_only_recipients(self) -> bool:
        """True when any roster row is an email-only address (no linked app account).

        Drives the composer's "email only, no push/bell" note: a class guest registrant or a guild
        custom mailing-list address can be reached by email but never by push or the in-app bell.
        """
        return any(value.startswith("custom:") for value, _label in self.recipient_choices)

    def _clean_recipients(self, cleaned: dict[str, Any], audience: str) -> dict[str, Any]:
        """Turn the submitted recipient checklist (+ any added members) into the stored selection.

        Members (``user:<pk>``) may be ANY member — a roster row OR one added via the "add anyone"
        search — so they validate against the full member list, not just the roster. One the
        draft already held stays valid even if they have left that list since (#614). Custom
        (``custom:<addr>``) values are the roster's addresses, plus on a guild or class any valid
        address typed into "Add email addresses" (#729). An unchanged submission (exactly the
        roster, nothing added or removed) collapses to ``{}`` = "everyone in the audience" (the
        default); anything else stores ``{"users": [...], "custom": [...]}``.
        """
        roster_values = {value for value, _label in self.recipient_choices}
        submitted = list(dict.fromkeys(cleaned.get("recipients") or []))
        chosen_users = [
            v for v in submitted if v.startswith("user:") and (v in roster_values or self._addable_off_roster(v))
        ]
        chosen_custom = [
            v
            for v in submitted
            if v.startswith("custom:") and (v in roster_values or self._addable_address(v, roster_values))
        ]
        chosen = chosen_users + chosen_custom

        # Nothing chosen (an untouched or all-unchecked checklist — HTML omits unchecked boxes, so
        # the two are indistinguishable) OR exactly the roster → ``{}`` = everyone in the audience,
        # the default. Anything else (a subset, or an added off-roster member) is stored explicitly.
        if not chosen or set(chosen) == roster_values:
            return {}
        return {
            "users": [int(v.split(":", 1)[1]) for v in chosen_users],
            "custom": [v.split(":", 1)[1] for v in chosen_custom],
        }


class EmailPollComposeForm(forms.Form):
    """The Poll side of Email Members (#1142): title, intro, how long it runs and its three switches.

    Its questions are :class:`EmailPollQuestionFormSet`; the audience and recipients stay on
    :class:`AnnouncementComposeForm`, so a poll reaches whoever an email to that audience would.
    """

    prefix = "poll"

    title = forms.CharField(
        max_length=300,
        label="Title",
        error_messages={"required": "Give the poll a title."},
        help_text="What the poll is about. It is the email's subject: Poll: <title>.",
    )
    intro = forms.CharField(
        required=False,
        max_length=INTRO_MAX_LENGTH,
        label="Intro (optional)",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="A short note above the questions and in the email.",
    )
    run_days = forms.TypedChoiceField(
        choices=RunLength.choices, coerce=int, initial=RunLength.ONE_WEEK, label="Runs for", widget=forms.RadioSelect
    )
    send_email = forms.BooleanField(
        required=False,
        initial=True,
        label="Email when it goes live",
        widget=forms.CheckboxInput(attrs={"x-on:change": "pollEmailOn = $el.checked"}),
    )
    remind = forms.BooleanField(
        required=False,
        initial=False,
        label="Remind before it closes",
        widget=forms.CheckboxInput(attrs={"x-on:change": "remindOn = $el.checked"}),
    )
    remind_days_before = forms.TypedChoiceField(
        choices=ReminderLead.choices,
        coerce=int,
        required=False,
        initial=ReminderLead.ONE_DAY,
        label="When to remind",
    )
    audience_only = forms.BooleanField(required=False, initial=False, label="Only the people it was sent to can answer")
    public_results = forms.BooleanField(required=False, initial=False, label="Public results")

    def clean(self) -> dict[str, Any]:
        """Refuse a reminder that would go out before the poll opens; without the switch, no reminder."""
        cleaned = super().clean() or {}
        if not cleaned.get("remind"):
            cleaned["remind_days_before"] = None
            return cleaned
        days = cleaned.get("remind_days_before")
        run_days = cleaned.get("run_days")
        if days is None:
            self.add_error("remind_days_before", "Pick when to remind.")
        elif run_days is not None and days >= run_days:
            self.add_error(
                "remind_days_before",
                "That reminder would go out before the poll opens. Pick an earlier reminder or a longer run.",
            )
        return cleaned

    @property
    def selected_days(self) -> int:
        """The Runs for chip shown as chosen: what was posted when it is a length, else a week."""
        value = str(self["run_days"].value())
        lengths = {str(length.value): int(length.value) for length in RunLength}
        return lengths[value] if value in lengths else int(RunLength.ONE_WEEK)

    @property
    def closes_preview(self) -> str:
        """The Closes line before any script runs: now plus the chosen length, as the server writes it."""
        return closes_label(timezone.now() + timedelta(days=self.selected_days))

    def draft_data(self, questions: BaseEmailPollQuestionFormSet) -> PollDraft:
        """The validated poll for :meth:`AnnouncementDraft.save_from_form`."""
        cd = self.cleaned_data
        return PollDraft(
            title=cd["title"],
            intro=cd["intro"],
            run_days=cd["run_days"],
            send_email=cd["send_email"],
            remind_days_before=cd["remind_days_before"],
            audience_only=cd["audience_only"],
            questions=questions.specs,
            public_results=cd["public_results"],
        )

    @classmethod
    def initial_for(cls, poll: EmailPoll | None) -> dict[str, Any]:
        """A saved draft poll as the form's initial values, or the defaults for a new one."""
        if poll is None:
            return {}
        return {
            "title": poll.draft.title,
            "intro": poll.intro,
            "run_days": poll.run_days,
            "send_email": poll.draft.send_email,
            "remind": poll.remind_days_before is not None,
            "remind_days_before": poll.remind_days_before or ReminderLead.ONE_DAY,
            "audience_only": poll.audience_only,
            "public_results": poll.public_results,
        }


#: The option fields each question carries; rows past the filled ones stay hidden until + Add option.
OPTION_FIELDS = tuple(f"option_{n}" for n in range(1, MAX_OPTIONS + 1))


class EmailPollQuestionForm(forms.Form):
    """One question in the poll composer: its text, its type and up to four options."""

    text = forms.CharField(
        max_length=QUESTION_MAX_LENGTH, label="Question", error_messages={"required": "Write the question."}
    )
    kind = forms.ChoiceField(choices=QuestionKind.choices, initial=QuestionKind.PICK_ONE, label="Type")
    write_in = forms.CharField(
        required=False,
        max_length=ANSWER_MAX_LENGTH,
        label="Write-in option",
        help_text="Its name, such as Another time. Picking it lets the member type their own answer.",
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Add the four option fields, each optional: blank rows are dropped, never counted."""
        super().__init__(*args, **kwargs)
        for number, name in enumerate(OPTION_FIELDS, start=1):
            self.fields[name] = forms.CharField(required=False, max_length=ANSWER_MAX_LENGTH, label=f"Option {number}")

    def has_changed(self) -> bool:
        """Whether anything was typed: a row with no question and no option is empty, whatever its type.

        The type select always posts a value, so without this an added row left blank, or the gap
        a deleted row leaves, would read as a question missing its text.
        """
        return any(
            (self.data.get(self.add_prefix(name)) or "").strip() for name in ("text", "write_in", *OPTION_FIELDS)
        )

    def clean(self) -> dict[str, Any]:
        """A pick question needs 2 to 4 filled options, a write-in counting as one; an open-ended one keeps none."""
        cleaned = super().clean() or {}
        if cleaned.get("kind") in (QuestionKind.PICK_ONE, QuestionKind.PICK_ANY):
            count = len(self.spec_options(cleaned)) + (1 if (cleaned.get("write_in") or "").strip() else 0)
            if not MIN_OPTIONS <= count <= MAX_OPTIONS:
                self.add_error(
                    None, f"Give this question {MIN_OPTIONS} to {MAX_OPTIONS} options, a write-in counting as one."
                )
        return cleaned

    @staticmethod
    def spec_options(cleaned: dict[str, Any]) -> list[str]:
        """The filled options in order, blank rows dropped (the model's ``QuestionSpec.filled_options``)."""
        return QuestionSpec("", "", tuple(cleaned.get(name) or "" for name in OPTION_FIELDS)).filled_options

    @property
    def spec(self) -> QuestionSpec:
        """This question for :meth:`polls.models.EmailPoll.replace_questions`."""
        cd = self.cleaned_data
        if cd["kind"] == QuestionKind.OPEN:
            return QuestionSpec(text=cd["text"], kind=cd["kind"])
        return QuestionSpec(
            text=cd["text"], kind=cd["kind"], options=tuple(self.spec_options(cd)), write_in=cd["write_in"]
        )

    @property
    def option_rows(self) -> list[forms.BoundField]:
        """The four option fields, in order, for the template."""
        return [self[name] for name in OPTION_FIELDS]

    @property
    def options_shown(self) -> int:
        """How many option rows start visible: the filled ones, at least two, less one for a write-in."""
        filled = sum(1 for name in OPTION_FIELDS if (self[name].value() or "").strip())
        return max(MIN_OPTIONS - (1 if self.has_write_in else 0), filled, 1)

    @property
    def has_write_in(self) -> bool:
        """Whether the question carries a write-in option, so its row starts open."""
        return bool((self["write_in"].value() or "").strip())


class BaseEmailPollQuestionFormSet(forms.BaseFormSet):  # type: ignore[type-arg]
    """The question list: one to ten questions; an untouched added row is skipped.

    Removing a row in the browser leaves a gap in the posted indexes, so a bound set counts every
    row as an added one (``initial_form_count`` is 0): a missing or untouched row is empty and
    skipped rather than an error on a question nobody can see. For the same reason the posted row
    count may run past ten; ``validate_max`` counts only the rows with something in them.
    """

    default_error_messages = {
        **forms.BaseFormSet.default_error_messages,
        "too_many_forms": "A poll has at most %(num)d questions.",
    }

    def initial_form_count(self) -> int:
        """No initial rows once posted, so every row may be left out."""
        return 0 if self.is_bound else super().initial_form_count()

    def clean(self) -> None:
        """At least one question."""
        super().clean()
        if not any(self.errors) and not self.specs:
            raise forms.ValidationError("Add at least one question.")

    @property
    def specs(self) -> list[QuestionSpec]:
        """The written questions in order."""
        return [form.spec for form in self.forms if form.cleaned_data]

    @classmethod
    def initial_for(cls, poll: EmailPoll | None) -> list[dict[str, Any]]:
        """A saved draft's questions as initial rows, or one blank question for a new poll."""
        if poll is None:
            return [{"kind": QuestionKind.PICK_ONE}]
        rows = []
        for question in poll.questions.prefetch_related("options"):
            row: dict[str, Any] = {"text": question.text, "kind": question.kind}
            options = list(question.options.all())
            for name, option in zip(OPTION_FIELDS, [o for o in options if not o.is_write_in], strict=False):
                row[name] = option.text
            row["write_in"] = next((o.text for o in options if o.is_write_in), "")
            rows.append(row)
        return rows or [{"kind": QuestionKind.PICK_ONE}]


EmailPollQuestionFormSet = forms.formset_factory(
    EmailPollQuestionForm,
    formset=BaseEmailPollQuestionFormSet,
    extra=0,
    max_num=MAX_QUESTIONS,
    validate_max=True,
)


class MonthlyUpdateForm(forms.Form):
    """Compose the Monthly Update (#1778) on the Monthly Update page.

    The lines are last month's changelog entries (:func:`core.monthly_update.draft_lines`), not made
    or deleted here. Each line gets fields named by its entry's slug: a ``keep_`` toggle, its
    ``text_`` and a ``place_`` choice of Also New, Fixed or The Big Three, starting where the
    changelog's feature or fix suggests (the guess is wrong after an internal minor release). A kept
    line must say something in at most :data:`~core.monthly_update.MAX_LINE_CHARS` characters,
    The Big Three holds at most :data:`~core.monthly_update.BIG_THREE`, and at least one line is
    kept (:meth:`clean`). :meth:`update` hands back the composed :class:`~core.monthly_update.MonthlyUpdate`.
    """

    subject = forms.CharField(max_length=300, label="Subject", help_text="The email's subject line.")
    preheader = forms.CharField(
        max_length=200,
        required=False,
        label="Inbox preview line",
        help_text="The gray preview line next to the subject in the inbox. About 90 characters.",
    )
    coming_soon = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
        label="Coming Soon",
        help_text="Optional. One line each. Left empty, the email leaves this section out.",
    )
    feedback = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 4}),
        label="Tell Us What You Think",
        help_text=(
            "The next Member Portal Roundtable and where to send feedback. [Words](link) shows the words "
            "as a link. A blank line starts a new paragraph."
        ),
    )
    preview_role = forms.ChoiceField(
        choices=list(PREVIEW_ROLES.items()),
        initial="members",
        label="Show It As",
        help_text="Preview and Send test show the email as someone with this role gets it.",
    )

    def __init__(self, *args: Any, lines: list[Line] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.lines = draft_lines() if lines is None else lines
        for line in self.lines:
            self.fields[f"keep_{line.slug}"] = forms.BooleanField(
                required=False, initial=True, label="Keep", help_text="Off leaves this line out of the email."
            )
            self.fields[f"text_{line.slug}"] = forms.CharField(
                required=False,
                initial=line.text,
                label="Line",
                help_text=f"At most {MAX_LINE_CHARS} characters, in plain words.",
            )
            # The guess from the changelog (feature or fix) is only where the line starts.
            self.fields[f"place_{line.slug}"] = forms.ChoiceField(
                choices=[(Placement.ALSO, Placement.ALSO.label), (Placement.FIXED, Placement.FIXED.label)]
                + [(Placement.BIG, Placement.BIG.label)],
                initial=line.placement,
                label="Section",
                help_text=f"Move it to Also New or Fixed. Up to {BIG_THREE} lines go in The Big Three.",
            )
            if line.picture_url:
                self.fields[f"picture_{line.slug}"] = forms.BooleanField(
                    required=False,
                    initial=True,
                    label="Show picture",
                    help_text="Its walkthrough's first screenshot, shown when the line is in The Big Three.",
                )

    @classmethod
    def fresh(cls) -> MonthlyUpdateForm:
        """A new draft: last month's lines, the default subject and Tell Us What You Think prefilled."""
        return cls(initial={"subject": default_subject(), "feedback": feedback_text(), "preview_role": "members"})

    def line_rows(self) -> list[dict[str, Any]]:
        """``{line, keep, text, place, picture}`` per line, features first; ``picture`` is None with no shot."""
        ordered = [line for line in self.lines if line.kind == Kind.FEATURE] + [
            line for line in self.lines if line.kind == Kind.FIX
        ]
        return [
            {
                "line": line,
                "keep": self[f"keep_{line.slug}"],
                "text": self[f"text_{line.slug}"],
                "place": self[f"place_{line.slug}"],
                "picture": self[f"picture_{line.slug}"] if line.picture_url else None,
            }
            for line in ordered
        ]

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        kept = [line for line in self.lines if cleaned[f"keep_{line.slug}"]]
        if not kept:
            raise forms.ValidationError("Keep at least one line to send.")
        for line in kept:
            name = f"text_{line.slug}"
            text = cleaned[name].strip()
            cleaned[name] = text
            if not text:
                self.add_error(name, "Write this line, or turn Keep off.")
            elif len(text) > MAX_LINE_CHARS:
                self.add_error(name, f"“{text[:60]}…” is {len(text)} characters. Keep it to {MAX_LINE_CHARS}.")
        big = [line for line in kept if cleaned.get(f"place_{line.slug}") == Placement.BIG]
        if len(big) > BIG_THREE:
            names = ", ".join(f"“{cleaned[f'text_{line.slug}'][:40]}”" for line in big)
            raise forms.ValidationError(
                f"The Big Three holds {BIG_THREE} lines, and {len(big)} are in it: {names}. Move one back to Also New."
            )
        return cleaned

    def update(self) -> MonthlyUpdate:
        """The email as composed: the kept lines with their words and sections. Call after :meth:`is_valid`."""
        lines = tuple(
            replace(
                line,
                text=self.cleaned_data[f"text_{line.slug}"],
                placement=self.cleaned_data[f"place_{line.slug}"],
                show_picture=bool(line.picture_url) and self.cleaned_data[f"picture_{line.slug}"],
            )
            for line in self.lines
            if self.cleaned_data[f"keep_{line.slug}"]
        )
        return MonthlyUpdate(
            subject=self.cleaned_data["subject"],
            preheader=self.cleaned_data["preheader"],
            month=month_label(),
            lines=lines,
            coming_soon=self.cleaned_data["coming_soon"],
            feedback=self.cleaned_data["feedback"],
            roundtable_url=roundtable_url(),
        )


class VotingSettingsForm(forms.ModelForm):
    """Admin form for the VotingSettings singleton (the Voting → Settings tab)."""

    class Meta:
        model = VotingSettings
        fields = [
            "reminder_lead_days",
            "minimum_pool_floor",
            "reminders_enabled",
            "send_vote_soon_enabled",
            "send_officer_reminder_enabled",
            "auto_snapshot_enabled",
        ]
        labels = {
            "reminder_lead_days": "Reminder lead time (days)",
            "minimum_pool_floor": "Minimum pool floor ($)",
            "reminders_enabled": "Send 'Polls closing soon!' reminders",
            "send_vote_soon_enabled": "Send 'Vote soon!' nudges",
            "send_officer_reminder_enabled": "Send officer turnout heads-up",
            "auto_snapshot_enabled": "Auto-take the cycle-end snapshot",
        }

    def clean_reminder_lead_days(self) -> int:
        days = self.cleaned_data["reminder_lead_days"]
        if days < 1:
            raise forms.ValidationError("Send the reminder at least 1 day before close.")
        return days

    def clean_minimum_pool_floor(self) -> Decimal:
        floor = self.cleaned_data["minimum_pool_floor"]
        if floor < 0:
            raise forms.ValidationError("The pool floor can't be negative.")
        return floor


# ── Interactive space map ────────────────────────────────────────────────────


class FloorplanForm(forms.ModelForm):
    """One floor row on the map editor's Floors tab."""

    class Meta:
        model = Floorplan
        fields = ["name", "aspect_ratio", "image", "caption", "sort_order", "is_published"]
        widgets = {"sort_order": forms.HiddenInput()}
        labels = {
            "name": "Floor name",
            "aspect_ratio": "Shape (width ÷ height)",
            "image": "Reference underlay (optional)",
            "caption": "Caption",
            "is_published": "Show this floor on the map",
        }


FloorplanFormSet = forms.modelformset_factory(Floorplan, form=FloorplanForm, extra=0, can_delete=True)


class MapHotspotForm(forms.ModelForm):
    """One marker row on the map editor's Placement tab — **structural fields only**.

    Coordinates are deliberately absent: the visual editor owns ``x/y/w/h`` through
    :class:`MapHotspotPositionForm`, so saving this formset can never clobber a marker
    an admin just dragged. A row switched between region and pin has its dimensions
    reconciled here (a region with no box gets a centred default the admin can drag; a
    pin drops its box) because the model's ``ck_maphotspot_region_has_dims`` constraint
    would otherwise reject the save with a database error rather than a friendly one.
    """

    #: The centred starter box (percent w/h) a brand-new region gets before it's dragged.
    DEFAULT_REGION_W = Decimal("20.00")
    DEFAULT_REGION_H = Decimal("15.00")

    class Meta:
        model = MapHotspot
        fields = ["space", "kind", "shape", "label", "description", "guild", "sort_order"]
        widgets = {"sort_order": forms.HiddenInput(), "description": forms.Textarea(attrs={"rows": 2})}
        labels = {"space": "Linked space", "label": "Marker label", "guild": "Links to guild"}
        help_texts = {
            "guild": "Optional — a shop or room that is a guild's home links straight to its page.",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        guild_field = cast(forms.ModelChoiceField, self.fields["guild"])
        guild_field.queryset = Guild.objects.order_by("name")

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        kind = cleaned.get("kind")
        shape = cleaned.get("shape")
        space = cleaned.get("space")
        label = (cleaned.get("label") or "").strip()
        if kind in MapHotspot.REQUESTABLE_KINDS and space is None:
            self.add_error("space", "Pick the space this marker stands for.")
        # A wall is pure decoration — it carries neither a space nor a label.
        needs_label = kind not in MapHotspot.REQUESTABLE_KINDS and kind not in MapHotspot.DECORATIVE_KINDS
        if needs_label and space is None and not label:
            self.add_error("label", "Give this marker a label so members know what it is.")
        if shape == MapHotspot.Shape.REGION:
            if self.instance.w is None or self.instance.h is None:
                self.instance.w = self.DEFAULT_REGION_W
                self.instance.h = self.DEFAULT_REGION_H
        elif shape == MapHotspot.Shape.PIN:
            self.instance.w = None
            self.instance.h = None
        return cleaned


MapHotspotFormSet = forms.inlineformset_factory(Floorplan, MapHotspot, form=MapHotspotForm, extra=0, can_delete=True)


class MapHotspotEditForm(MapHotspotForm):
    """One marker's editor, opened by clicking its tile on the map.

    The map-first replacement for the old row-per-marker formset: an admin clicks a tile and
    edits everything members see about it — the same structural fields as :class:`MapHotspotForm`
    plus ``status``. ``status`` is not a marker field; it lives on the linked :class:`Space`
    (Airtable's system of record), so the *view* applies it after ``save()`` and the field is
    ignored for a marker with no space. Coordinates stay absent for the same two-write-path
    reason as the parent form — dragging owns ``x/y/w/h``.
    """

    status = forms.ChoiceField(
        required=False,
        choices=Space.Status.choices,
        label="Status",
        help_text="Only a marker linked to a space carries a status.",
    )

    class Meta(MapHotspotForm.Meta):
        fields = ["kind", "shape", "space", "label", "description", "guild"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.space_id:
            self.fields["status"].initial = self.instance.space.status


class SpaceDetailEditForm(forms.ModelForm):
    """The in-modal, trimmed editor for one marker, opened from the public Spaces map popup.

    The routine-edit path (item 9): an admin edits exactly the four things members read on the
    space-detail card — ``status``, the ``guild`` link, the ``label`` and the ``description`` —
    straight from the popup, without opening the full "Edit This Map" placement editor. It is a
    strict subset of :class:`MapHotspotEditForm`: ``kind``/``shape``/``space`` stay structural
    (full editor only) and price/size stay read-only (Airtable owns them), so none of them are
    fields here. Like the placement editor, ``status`` is not a marker field — it lives on the
    linked :class:`Space` (Airtable's system of record), so the *view* applies it after ``save()``
    via ``_apply_marker_status`` and the field is ignored for a marker with no space.
    """

    status = forms.ChoiceField(
        required=False,
        choices=Space.Status.choices,
        label="Status",
        help_text="Only a marker linked to a space carries a status.",
    )

    class Meta:
        model = MapHotspot
        fields = ["label", "description", "guild"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}
        labels = {"label": "Marker label", "guild": "Links to guild"}
        help_texts = {
            "guild": "Optional — link this marker straight to a guild's page.",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        guild_field = cast(forms.ModelChoiceField, self.fields["guild"])
        guild_field.queryset = Guild.objects.filter(is_active=True).order_by("name")
        if self.instance.pk and self.instance.space_id:
            self.fields["status"].initial = self.instance.space.status

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        label = (cleaned.get("label") or "").strip()
        # A space-bound marker shows its space's code, so its label is free to be blank; a
        # facility/info marker shows its label, so that label can't be blanked away here.
        # Walls are decorative and never edited from the popup, but stay exempt for safety.
        needs_label = self.instance.space_id is None and self.instance.kind not in MapHotspot.DECORATIVE_KINDS
        if needs_label and not label:
            self.add_error("label", "Give this marker a label so members know what it is.")
        return cleaned


class MapHotspotPositionForm(forms.Form):
    """The visual editor's drag/resize payload for ONE marker, in image percentages.

    The only write path for coordinates. Bounds are enforced here (not in the view) so a
    dragged marker can never be stored running off the edge of its floor plan, and so the
    JSON endpoint's 400 carries a real, human message.
    """

    x = forms.DecimalField(max_digits=5, decimal_places=2, min_value=Decimal("0"), max_value=Decimal("100"))
    y = forms.DecimalField(max_digits=5, decimal_places=2, min_value=Decimal("0"), max_value=Decimal("100"))
    w = forms.DecimalField(
        max_digits=5, decimal_places=2, required=False, min_value=Decimal("0.01"), max_value=Decimal("100")
    )
    h = forms.DecimalField(
        max_digits=5, decimal_places=2, required=False, min_value=Decimal("0.01"), max_value=Decimal("100")
    )

    def __init__(self, *args: Any, hotspot: MapHotspot, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hotspot = hotspot

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        x, y = cleaned.get("x"), cleaned.get("y")
        w, h = cleaned.get("w"), cleaned.get("h")
        if self.hotspot.shape == MapHotspot.Shape.REGION:
            if w is None or h is None:
                raise forms.ValidationError("A region needs a width and height; a pin doesn't.")
            if x is not None and y is not None and (x + w > 100 or y + h > 100):
                raise forms.ValidationError("This marker runs off the edge of the floor plan.")
        else:
            cleaned["w"] = None
            cleaned["h"] = None
        return cleaned

    def error_message(self) -> str:
        """One flat sentence for the editor's error toast (the endpoint returns JSON)."""
        return " ".join(str(e) for errors in self.errors.values() for e in errors)

    def apply(self) -> MapHotspot:
        """Persist ONLY the coordinate fields — structural data is the formset's job."""
        self.hotspot.x = self.cleaned_data["x"]
        self.hotspot.y = self.cleaned_data["y"]
        self.hotspot.w = self.cleaned_data["w"]
        self.hotspot.h = self.cleaned_data["h"]
        self.hotspot.save(update_fields=["x", "y", "w", "h", "updated_at"])
        return self.hotspot


class SpaceRequestForm(forms.Form):
    """A member's one-field ask for a studio or cubby, raised from the map's detail panel."""

    message = forms.CharField(
        label="Anything we should know? (optional)",
        required=False,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "e.g. I'd use it for pottery storage."}),
    )

    def __init__(self, *args: Any, hotspot: MapHotspot, member: Member, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hotspot = hotspot
        self.member = member
        self.fields["message"].help_text = f"This goes to {self._audience_label()}."

    def _audience_label(self) -> str:
        # Every request now goes to the makerspace admins (see SpaceRequest._notify_submitted).
        return "the makerspace admins"

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        if not self.hotspot.is_requestable:
            raise forms.ValidationError("That space isn't open for requests right now.")
        if self.member.status != Member.Status.ACTIVE:
            raise forms.ValidationError("Requesting a space needs an active membership.")
        already = SpaceRequest.objects.filter(
            requester=self.member,
            space=self.hotspot.space,
            state=SpaceRequest.ModerationState.PENDING,
        ).exists()
        if already:
            raise forms.ValidationError("You already have a pending request for this space.")
        return cleaned

    def save(self) -> SpaceRequest:
        """Create the request and fire its reviewer notification."""
        kind = SpaceRequest.RequestKind.CUBBY if self.hotspot.cta_kind == "cubby" else SpaceRequest.RequestKind.LEASE
        request = SpaceRequest(
            space=self.hotspot.space,
            hotspot=self.hotspot,
            kind=kind,
            message=self.cleaned_data["message"],
        )
        request.submit(requester=self.member)
        return request


class SpaceRequestDecisionForm(forms.Form):
    """A reviewer's verdict on a space request.

    There is no changes-requested outcome — a space request has no editable body, so
    "not this one" is a decline, and a decline must carry a note the member can read.
    """

    DECISION_CHOICES = [("approve", "Approve"), ("decline", "Decline")]

    decision = forms.ChoiceField(choices=DECISION_CHOICES)
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        decision = cleaned.get("decision")
        notes = (cleaned.get("notes") or "").strip()
        if decision == "decline" and not notes:
            self.add_error("notes", "Add a note so the member knows why.")
        return cleaned


class TourStateForm(forms.Form):
    """Validation for the guided-tour state endpoint (Spec C §5).

    ``tour_key`` comes from the URL and is injected into the form's data by the
    view; an unknown key is a 404, a bad ``status`` a 400. A client can only
    ever write ``completed`` or ``dismissed`` — never ``offered``.
    """

    tour_key = forms.CharField()
    status = forms.ChoiceField(choices=[("completed", "completed"), ("dismissed", "dismissed")])

    def clean_tour_key(self) -> str:
        from core.tours import TOURS

        tour_key = self.cleaned_data["tour_key"]
        if tour_key not in TOURS:
            raise forms.ValidationError("Unknown tour.")
        return cast(str, tour_key)


class TourSettingsForm(forms.ModelForm):
    """The one-toggle "Guided tours" card in Settings → Notifications (Spec C §6.4)."""

    class Meta:
        model = Member
        fields = ["guided_tours_enabled"]


class EquipmentWayForm(forms.Form):
    """One way to qualify on the Ways to Qualify editor (#747): the orientations a member must all complete.

    The pills list every orientation the item can use (``offered``, built once by
    :class:`EquipmentForm`), each with its duration. ``way_number`` and ``is_saved`` are set
    by :meth:`BaseEquipmentWayFormSet.number_ways`: the "Way N" the manager sees, and whether
    the card shows Delete (a saved way) or Remove (one added since the page loaded).
    """

    #: The summary line of a way with nothing ticked; Save skips it.
    NOTHING_TICKED = "Nothing ticked yet"

    orientations = forms.MultipleChoiceField(required=False, widget=forms.CheckboxSelectMultiple)

    def __init__(
        self,
        *args: Any,
        offered: dict[str, OrientationType],
        pill_meta: dict[str, str],
        shown: set[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        # Every way validates in full: an empty way is skipped by the formset on purpose, never
        # by Django's unchanged extra form shortcut, which would drop the ticks of a new way
        # that happens to match a saved way's.
        self.empty_permitted = False
        self.offered = offered
        self.pill_meta = pill_meta
        self.shown = shown
        cast(forms.MultipleChoiceField, self.fields["orientations"]).choices = [
            (pk, orientation_type.name) for pk, orientation_type in offered.items()
        ]
        self.way_number = 0
        self.is_saved = False

    def picked(self) -> list[OrientationType]:
        """The ticked types in the pills' order, read from ``cleaned_data`` (empty for an untouched new way)."""
        ticked = set(getattr(self, "cleaned_data", {}).get("orientations", []))
        return [orientation_type for pk, orientation_type in self.offered.items() if pk in ticked]

    def pills(self) -> list[dict[str, Any]]:
        """Each shown orientation as the template draws its pill: value, id, name, meta line and ticked state.

        ``shown`` (None for all) narrows the pills to the guild's types; a ticked one always
        shows, so a refused pick stays in view beside its error.
        """
        bound = self["orientations"]
        ticked = {str(value) for value in (bound.value() or [])}
        return [
            {
                "value": pk,
                "id": f"{bound.auto_id}_{index}",
                "name": orientation_type.name,
                "meta": self.pill_meta[pk],
                "checked": pk in ticked,
            }
            for index, (pk, orientation_type) in enumerate(self.offered.items())
            if self.shown is None or pk in self.shown or pk in ticked
        ]

    def chosen(self) -> list[dict[str, Any]]:
        """The ticked pills, which the collapsed card shows read only beside "Way N"."""
        return [pill for pill in self.pills() if pill["checked"]]

    def summary(self) -> str:
        """The line beside "Way N" while it is open: "CNC Machine Orientation", "Both Session 1 of 2 and Session 2 of 2"."""
        names = [pill["name"] for pill in self.chosen()]
        if not names:
            return self.NOTHING_TICKED
        if len(names) == 1:
            return str(names[0])
        phrase = orientation_way_phrase(names)
        return phrase[0].upper() + phrase[1:]


class BaseEquipmentWayFormSet(forms.BaseFormSet):
    """The Ways to Qualify list (#747), validated as a whole.

    An empty way is skipped, never an error, so an abandoned "+ Add Another Way" never
    blocks the Save. Two ways with the same orientations are refused by number ("Way 3 is
    the same as Way 2"), and an orientation may sit in one way only, which is also what
    ``uq_equip_unlock_orient`` holds the rows to. ``guild`` and ``equipment_pk`` are set by
    :meth:`EquipmentForm.clean` before validation, for the guild rule.
    """

    #: The posted prefix; the template's cloned way and the management form read it.
    prefix_name: ClassVar[str] = "ways"
    FOREIGN_TYPE = "Pick orientations offered by the chosen guild, or this equipment's own orientations."

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.guild: Guild | None = None
        self.equipment_pk: int | None = None

    def _deleting(self, form: forms.Form) -> bool:
        """Whether the posted DELETE is ticked, readable before validation (numbering happens first)."""
        return bool(form["DELETE"].value())

    def number_ways(self) -> None:
        """Number the ways the manager sees, 1..n, skipping a deleted one; mark which were saved."""
        number = 0
        for index, form in enumerate(self.forms):
            way_form = cast(EquipmentWayForm, form)
            way_form.is_saved = index < self.initial_form_count()
            if self._deleting(form):
                way_form.way_number = 0
                continue
            number += 1
            way_form.way_number = number

    def live_forms(self) -> list[EquipmentWayForm]:
        """The ways not being deleted, in order."""
        return [
            cast(EquipmentWayForm, form)
            for form in self.forms
            if not getattr(form, "cleaned_data", {}).get(forms.formsets.DELETION_FIELD_NAME)
        ]

    def clean(self) -> None:
        if any(self.errors):
            return
        self._refuse_repeats()
        if self.guild is not None:
            self._refuse_other_guilds_types(self.guild)

    def _refuse_repeats(self) -> None:
        """Two ways with the same orientations, or one orientation in two ways, named by their numbers."""
        same: dict[frozenset[int], int] = {}
        way_of: dict[int, int] = {}
        for form in self.live_forms():
            types = form.picked()
            if not types:
                continue
            key = frozenset(orientation_type.pk for orientation_type in types)
            if key in same:
                raise forms.ValidationError(
                    f"Way {form.way_number} is the same as Way {same[key]}. Delete one of them."
                )
            same[key] = form.way_number
            for orientation_type in types:
                if orientation_type.pk in way_of:
                    raise forms.ValidationError(
                        f"{orientation_type.name} is in Way {way_of[orientation_type.pk]} and Way {form.way_number}. "
                        "An orientation can be in one way only."
                    )
                way_of[orientation_type.pk] = form.way_number

    def _refuse_other_guilds_types(self, guild: Guild) -> None:
        """Guild run equipment unlocks on its guild's types; its OWN types are always legal, whatever the guild."""
        for form in self.live_forms():
            for orientation_type in form.picked():
                own = self.equipment_pk is not None and orientation_type.equipment_id == self.equipment_pk
                if orientation_type.guild_id != guild.pk and not own:
                    raise forms.ValidationError(self.FOREIGN_TYPE)

    def ways(self) -> list[list[OrientationType]]:
        """The ways to save, in order, without the empty ones."""
        return [types for types in (form.picked() for form in self.live_forms()) if types]


EquipmentWayFormSet = forms.formset_factory(EquipmentWayForm, formset=BaseEquipmentWayFormSet, extra=0, can_delete=True)


class EquipmentForm(forms.ModelForm):
    """Create/edit form for a piece of equipment (the Equipment directory, PR 1).

    Used by both the admin-gated add page and the manage panel's Details tab. Who may
    reserve it is the Ways to Qualify list (#747), ``ways_formset``: each way is the
    orientations a member must all complete, and finishing any one way is enough (none
    means any active member can book). The pills narrow to the owning guild's active types
    plus this equipment's own when the equipment already belongs to a guild; otherwise
    every guild's active types are offered, the house Makerspace guild being an operating
    convention, not a code concept.

    "+ New Orientation" (issue #466, posted as ``new_orientation=1``) brings
    ``new_type_form`` (an :class:`OrientationTypeForm`, prefix ``new_type``) along, and one
    Save then creates the equipment, its own type and a way holding just that type, in one
    transaction.

    A POST without the ways' management form leaves the ways as they are (and a new item
    with none): every surface that renders this form renders the list, so only a caller
    that never showed it omits it, and it must not clear the gate by accident.
    """

    #: The posted flag "+ New Orientation" sets (#466, #747).
    NEW_TYPE_FIELD = "new_orientation"
    # The nested type form's fields the partial renders; the rest keep their model defaults.
    NEW_TYPE_FIELDS = ("name", "duration_minutes", "default_seats", "price", "default_location")
    #: The refusal when a posted kind falls outside the kinds this form was opened with (#502).
    KIND_NOT_ALLOWED = "Space Managers can add rooms and spaces. Ask an Equipment Administrator to add a tool."

    class Meta:
        model = Equipment
        fields = [
            "name",
            "kind",
            "guild",
            "space",
            "photo",
            "description",
            "area",
            "reserves_location",
            "location_note",
            "usage_agreement_url",
            "usage_agreement_text",
            "is_active",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. CNC Router"}),
            "usage_agreement_url": forms.URLInput(attrs={"placeholder": "https://docs.google.com/document/..."}),
            "usage_agreement_text": forms.Textarea(attrs={"rows": 6}),
            "description": forms.Textarea(
                attrs={"rows": 5, "placeholder": "What is it, what can members make with it, any house rules."}
            ),
            "location_note": forms.TextInput(attrs={"placeholder": "e.g. Back corner of the wood shop"}),
        }

    def __init__(
        self,
        *args: Any,
        kinds: Collection[str] | None = None,
        guilds: QuerySet[Guild] | None = None,
        **kwargs: Any,
    ) -> None:
        """``kinds`` and ``guilds`` narrow the Kind and Guild pickers (#502); ``None`` offers everything.

        The add page and the manage panel's Details tab pass the viewer's scope
        (``hub.equipment_views._form_scope``): a Space Manager sees Room and Space (plus
        the item's current kind) and the guilds they lead or staff (plus the item's current
        guild); everyone else passes nothing and keeps today's full pickers. The
        restriction lives here, not in the view: the kind field refuses a posted kind
        outside the set with ``KIND_NOT_ALLOWED`` (Django rejects an out-of-choices value
        before ``clean`` runs, so this is where the refusal has to live), and the guild
        field refuses a guild outside the set with Django's own invalid choice, so a
        crafted POST gets the same answer as the picker. Standalone is always offered.
        """
        super().__init__(*args, **kwargs)
        kind_field = cast(forms.ChoiceField, self.fields["kind"])
        if kinds is not None:
            kind_field.choices = [(value, label) for value, label in Equipment.Kind.choices if value in kinds]
            kind_field.error_messages["invalid_choice"] = self.KIND_NOT_ALLOWED
        guild_field = cast(forms.ModelChoiceField, self.fields["guild"])
        guild_field.queryset = (Guild.objects.all() if guilds is None else guilds).order_by("name")
        guild_field.empty_label = "Standalone (run by the makerspace)"
        guild_field.required = False
        space_field = cast(forms.ModelChoiceField, self.fields["space"])
        space_field.queryset = Space.objects.order_by("space_id")
        space_field.empty_label = "No linked space"
        space_field.required = False
        # The saved ways stay choosable even when a type in them was since deactivated —
        # otherwise every later Details save fails validation (the inactive-selected bug,
        # both owner kinds). Inactive alternatives stay hidden. This equipment's own types
        # sort first.
        current_ways = self.instance.unlocking_ways() if self.instance.pk is not None else []
        current_ids = [orientation_type.pk for way in current_ways for orientation_type in way]
        types = (
            OrientationType.objects.filter(Q(is_active=True) | Q(pk__in=current_ids))
            .select_related("guild", "equipment")
            .annotate(
                own_rank=Case(When(equipment_id=self.instance.pk, then=Value(0)), default=Value(1))
                if self.instance.pk is not None
                else Value(1)
            )
            .order_by("own_rank", "guild__name", "sort_order", "name")
        )
        # Every way validates against the full set, so changing guild and orientation in one
        # POST validates against the POSTED guild (the formset enforces the match). The pills
        # only *show* the guild's types plus this equipment's own and the saved ones: the
        # item's guild on a fresh page, the posted guild when a Save comes back with errors.
        offered: dict[str, OrientationType] = {str(orientation_type.pk): orientation_type for orientation_type in types}
        shown_guild_id = self._shown_guild_id()
        shown: set[str] | None = (
            None
            if shown_guild_id is None
            else {
                pk
                for pk, orientation_type in offered.items()
                if orientation_type.guild_id == shown_guild_id
                or (self.instance.pk is not None and orientation_type.equipment_id == self.instance.pk)
                or orientation_type.pk in current_ids
            }
        )
        # A pill names its owner only when it is not this item's own or its guild's, so the
        # usual list reads as the mockup's short names and a standalone item's long list
        # still tells two guilds' "Basics" apart.
        pill_meta: dict[str, str] = {}
        for pk, orientation_type in offered.items():
            close_to_home = self.instance.pk is not None and (
                orientation_type.equipment_id == self.instance.pk
                or (self.instance.guild_id is not None and orientation_type.guild_id == self.instance.guild_id)
            )
            parts = [orientation_type.duration_label]
            if not close_to_home:
                parts.append(orientation_type.owner_name)
            pill_meta[pk] = " · ".join(parts)
        self.has_orientations_to_pick = bool(offered if shown is None else shown)
        prefix = BaseEquipmentWayFormSet.prefix_name
        self.edits_ways: bool = not self.is_bound or f"{prefix}-TOTAL_FORMS" in self.data
        self.ways_formset = EquipmentWayFormSet(
            self.data if self.is_bound and self.edits_ways else None,
            prefix=prefix,
            initial=[{"orientations": [str(orientation_type.pk) for orientation_type in way]} for way in current_ways],
            form_kwargs={"offered": offered, "pill_meta": pill_meta, "shown": shown},
        )
        cast(BaseEquipmentWayFormSet, self.ways_formset).number_ways()
        # The new type's form binds to the same POST only when "+ New Orientation" was used,
        # so a Save without it ignores its inputs. Its unrendered fields stop being required and
        # keep their model defaults (construct_instance leaves a defaulted field alone when the
        # POST omits it); the browser's required attribute is off because the inputs sit hidden
        # until the button is pressed, and the server reports blanks.
        self.creates_orientation_type: bool = (
            self.is_bound and self.data.get(self.add_prefix(self.NEW_TYPE_FIELD)) == "1"
        )
        self.new_type_form = OrientationTypeForm(
            self.data if self.creates_orientation_type else None, prefix="new_type", use_required_attribute=False
        )
        # The new type lists only this equipment, which its save adds (#658); the panel has no picker.
        del self.new_type_form.fields["uses_equipment"]
        for name in self.new_type_form.fields.keys() - set(self.NEW_TYPE_FIELDS):
            self.new_type_form.fields[name].required = False
        # The four short fields sit in one row of the panel, where the model hints wrap into
        # clutter; their labels carry the meaning. The name keeps its example hint.
        for name in ("duration_minutes", "default_seats", "price", "default_location"):
            self.new_type_form.fields[name].help_text = ""
        # Member-facing hints — the model help_text is written for admins/migrations and
        # would leak jargon (PROTECT, sync notes) into the form via form_field.html.
        self.fields["name"].help_text = ""
        self.fields["kind"].help_text = ""
        self.fields["guild"].help_text = "Pick the guild that runs this equipment, or leave it Standalone."
        self.fields["space"].help_text = "Optional. Link the physical room from the space map. We only read from it."
        self.fields["description"].help_text = ""
        self.fields["location_note"].help_text = "A short note that helps members find it."
        self.fields["location_note"].label = "Where to find it"
        setup_location_field(
            self, hint="The area it sits in. A reservation shows the area in use on its guild page. Optional."
        )
        self.fields[
            "reserves_location"
        ].help_text = (
            "For a room or space that is the whole Location. Each Location has one, under the Location's own guild."
        )
        # The usage agreement (#734): either, both or neither; any change asks every member again.
        agreement_link = self.fields["usage_agreement_url"]
        agreement_link.label = "Usage agreement link"
        agreement_link.help_text = (
            "Optional. A link to the agreement, such as a Google Doc. Members open it before they agree."
        )
        agreement_text = self.fields["usage_agreement_text"]
        agreement_text.label = "Usage agreement text"
        agreement_text.help_text = (
            "Optional. Shown in a scrolling box. Members agree once, after their orientation and before their "
            "first reservation. Any change to the link or text asks everyone to agree again."
        )
        self.fields["is_active"].help_text = "Members can see and book this equipment. Turn off to retire it."
        self.fields["is_active"].label = "Active"

    def _shown_guild_id(self) -> int | None:
        """The guild whose types the pills show: the posted one on a bound form, else the item's; None shows all."""
        if self.is_bound:
            posted = self.data.get(self.add_prefix("guild")) or ""
            return int(posted) if posted.isdigit() else None
        return self.instance.guild_id if self.instance.pk is not None else None

    @property
    def ways_count(self) -> int:
        """How many ways the editor shows (a deleted one waiting for Save is not counted)."""
        return sum(1 for form in self.ways_formset if cast(EquipmentWayForm, form).way_number)

    @property
    def ways_subject(self) -> str:
        """How the Ways to Qualify copy names the item: "the CNC Machine", or "this equipment" before it has a name."""
        return f"the {self.instance.name}" if self.instance.pk is not None else "this equipment"

    def is_valid(self) -> bool:
        """Validate the equipment, its ways and, when a new type is being made, its form too, so every error shows at once."""
        valid = super().is_valid()
        if self.is_bound and self.edits_ways:
            valid = self.ways_formset.is_valid() and valid
        if self.creates_orientation_type:
            valid = self.new_type_form.is_valid() and valid
        return valid

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        # The guild rule reads the POSTED guild, so the ways validate after it is known.
        ways = cast(BaseEquipmentWayFormSet, self.ways_formset)
        ways.guild = cleaned.get("guild")
        ways.equipment_pk = self.instance.pk
        if self.creates_orientation_type:
            self._refuse_duplicate_new_type_name()
        # A kind or guild refused on its own field has its error already; don't judge the location by a missing value.
        if cleaned.get("reserves_location") and {"area", "kind", "guild"} <= cleaned.keys():
            problem = Equipment.whole_location_problem(
                area=cleaned["area"], kind=cleaned["kind"], guild=cleaned["guild"], exclude_pk=self.instance.pk
            )
            if problem:
                self.add_error("reserves_location", problem)
        return cleaned

    def _refuse_duplicate_new_type_name(self) -> None:
        """Error beside the new type's name when this equipment already owns a type with it.

        ``uq_orienttype_equip_name`` is conditional, so the nested form's own unique check
        skips it (the gap ``BaseOrientationTypeFormSet.clean`` covers for the formset) and
        the save would IntegrityError instead. A new equipment owns nothing yet. Reads the
        posted name rather than ``cleaned_data`` so the duplicate shows in the same round as
        any other error on the nested form.
        """
        if self.instance.pk is None:
            return
        name = (self.new_type_form.data.get(self.new_type_form.add_prefix("name")) or "").strip()
        if not name:
            return
        taken = {
            existing.casefold() for existing in self.instance.owned_orientation_types.values_list("name", flat=True)
        }
        if name.casefold() in taken:
            self.new_type_form.add_error(
                "name", f'This equipment already has an orientation named "{name}". Give the new one its own name.'
            )

    def save(self, commit: bool = True) -> Equipment:
        """Save the equipment, its ways to qualify and, for "+ New Orientation", its type as a way of its own.

        One transaction: the type is created owned by the equipment (``guild`` empty) and
        active, then the ways are rewritten numbered 1..n with the new type last, so the
        gate is closed when the redirect lands.
        """
        if not commit:
            raise ValueError("EquipmentForm.save(commit=False) cannot save the ways to qualify; call save().")
        with transaction.atomic():
            equipment = cast(Equipment, super().save())
            ways: list[list[OrientationType]] | None = (
                cast(BaseEquipmentWayFormSet, self.ways_formset).ways() if self.is_bound and self.edits_ways else None
            )
            if self.creates_orientation_type:
                new_type = self.new_type_form.save(commit=False)
                new_type.equipment = equipment
                new_type.guild = None
                # Its slots happen at the equipment, so the type starts in the equipment's Location (#616).
                new_type.area = equipment.area
                # The Active toggle is not rendered here, and an unchecked checkbox posts as False.
                new_type.is_active = True
                new_type.save()
                ways = [*(ways if ways is not None else equipment.unlocking_ways()), [new_type]]
            if ways is not None:
                equipment.set_unlocking_ways(ways)
        return equipment


def equipment_hour_choices() -> list[tuple[str, str]]:
    """Full-day half-hour slots, 00:00 through 23:30, as ("HH:MM", "12:00 AM") pairs.

    Equipment hours run on the shop's clock, not the meeting-time window — late
    night sessions are normal shop life — so this list is deliberately wider than
    :func:`half_hour_time_choices` (which stays the 6 AM to 9:30 PM meeting
    picker). The latest possible window END is 23:30; a window never crosses
    midnight (the model's end-after-start constraint stands).
    """
    return [(f"{hour:02d}:{minute:02d}", _meeting_time_label(hour, minute)) for hour in range(24) for minute in (0, 30)]


_EQUIPMENT_DAY_CHOICES: list[tuple[str, str]] = [(str(value), label) for value, label in EquipmentHours.Weekday.choices]


class EquipmentHoursWindowForm(forms.Form):
    """One equipment-hours WINDOW — a start/end pair plus the days it applies to.

    The owner-requested shape: put the hours, then set the days those hours cover.
    Each window expands to the existing per-day :class:`EquipmentHours` rows on
    save (:meth:`Equipment.apply_hours_windows`); existing rows regroup by
    identical (start, end, active) window for display. Times are full-day
    half-hour ``<select>`` dropdowns (Rule 20); a legacy off-grid value
    round-trips via its own appended choice.
    """

    start_time = forms.ChoiceField(choices=equipment_hour_choices(), label="Opens")
    end_time = forms.ChoiceField(choices=equipment_hour_choices(), label="Closes")
    days = forms.TypedMultipleChoiceField(
        coerce=int,
        choices=_EQUIPMENT_DAY_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        label="Days",
        error_messages={"required": "Pick at least one day."},
    )
    is_active = forms.BooleanField(
        required=False, initial=True, label="Active", help_text="Pause a window without deleting it."
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name in ("start_time", "end_time"):
            value = (self.initial or {}).get(name)
            if not value:
                continue
            field = cast(forms.ChoiceField, self.fields[name])
            choices = cast("list[tuple[str, str]]", field.choices)
            if value not in {choice_value for choice_value, _ in choices}:
                hour, minute = (int(part) for part in value.split(":"))
                field.choices = [*choices, (value, _meeting_time_label(hour, minute))]

    def has_changed(self) -> bool:
        """A removed clone row (no posted keys) must stay a skippable blank extra.

        The Active toggle's ``initial=True`` would otherwise read "changed to off"
        for a row the user removed from the DOM, dragging its empty time/day fields
        into required-field validation and blocking the save.
        """
        changed = super().has_changed()
        if changed and self.empty_permitted:
            return any(name != "is_active" for name in self.changed_data)
        return changed

    def clean_start_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["start_time"])

    def clean_end_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["end_time"])

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        start = cleaned.get("start_time")
        end = cleaned.get("end_time")
        if start and end and end <= start:
            self.add_error("end_time", "The end time must be after the start time.")
        return cleaned


class _BaseEquipmentHoursWindowFormSet(forms.BaseFormSet):
    """Cross-window guard: two windows may not cover the same day with overlapping times."""

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        spans_by_day: dict[int, list[tuple[time, time]]] = {}
        for form in self.forms:
            data = form.cleaned_data
            if not data or data.get("DELETE"):
                continue
            for day in data["days"]:
                spans_by_day.setdefault(day, []).append((data["start_time"], data["end_time"]))
        labels = dict(EquipmentHours.Weekday.choices)
        for day, spans in spans_by_day.items():
            spans.sort()
            for (_start1, end1), (start2, _end2) in zip(spans, spans[1:], strict=False):
                # Strict inequality: a window ending 5:00 may meet one starting 5:00.
                if start2 < end1:
                    raise forms.ValidationError(f"Those hours overlap on {labels[day]}.")


EquipmentHoursWindowFormSet = forms.formset_factory(
    EquipmentHoursWindowForm, formset=_BaseEquipmentHoursWindowFormSet, extra=0, can_delete=True
)


def _dollar_input(placeholder: str = "") -> forms.TextInput:
    """A dollar amount box: text with a decimal keypad, so the server, not the browser, words the refusal."""
    return forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off", "placeholder": placeholder})


def _dollars_initial(cents: int) -> Decimal:
    """Stored cents as the dollar figure a box shows, always with cents: 2500 is 25.00."""
    return (Decimal(cents) / 100).quantize(Decimal("0.01"))


class EquipmentSettingsForm(LateCancelFeeFormMixin):
    """The Hours & Limits tab's availability + booking-limit fields (spec §7.4) and the late cancellation fee.

    The Availability card's "Active" switch is ``reservations_open``, the inverse of
    ``Equipment.is_closed`` (#731): on means members can reserve. The column keeps its
    name, so the form flips it on the way in and on the way out rather than migrating.
    The second switch, "Needs approval", is ``Equipment.requires_approval`` itself (#748).

    The Pricing card (#749): ``pricing`` picks Free, Donation based or Hourly. The hourly rate
    and the donation minimum and suggestion are entered in dollars and checked and saved only
    while their option is picked, so a hidden box never blocks a save and a stored rate waits,
    untouched, for its option to come back. The donation rules are the orientation form's.
    A POST from a page drawn before the card existed carries no ``pricing`` and changes nothing.

    Who gets paid (#749, part 2) is ``Equipment.payee``: a select of this item's managers with
    "No one yet" first. It hides under Free but still posts, so its value is kept; a POST
    without it (a page drawn before it existed) leaves the stored pick alone.
    """

    reservations_open = forms.BooleanField(
        required=False,
        label="Active",
        help_text=(
            "When on, members can reserve this equipment. Turn off to stop new reservations; "
            "existing reservations stay until you cancel them."
        ),
    )
    hourly_rate = forms.DecimalField(
        max_digits=8,
        decimal_places=2,
        required=False,
        label="Hourly rate",
        help_text="In dollars, from $1 to $500.",
        widget=_dollar_input(),
        error_messages={
            "invalid": "Enter the hourly rate in dollars, like 25 or 25.50.",
            "max_decimal_places": "The hourly rate must be in whole cents.",
            "max_digits": "The hourly rate must be between $1 and $500.",
            "max_whole_digits": "The hourly rate must be between $1 and $500.",
        },
    )
    donation_minimum = forms.DecimalField(
        max_digits=6,
        decimal_places=2,
        required=False,
        label="Minimum",
        help_text="In dollars. Blank or 0 means members may pay nothing; otherwise at least $1.",
        widget=_dollar_input(),
    )
    donation_suggested = forms.DecimalField(
        max_digits=6,
        decimal_places=2,
        required=False,
        label="Suggested donation",
        help_text="Optional. In dollars, at least the minimum and at least $1. The reserve form starts with it.",
        widget=_dollar_input(),
    )

    HOURLY_RATE_MISSING = "Enter an hourly rate, or pick Free."
    HOURLY_RATE_RANGE = "The hourly rate must be between $1 and $500."

    class Meta:
        model = Equipment
        fields = [
            "closed_message",
            "requires_approval",
            "min_duration_minutes",
            "max_duration_minutes",
            "max_advance_days",
            "max_active_reservations_per_member",
            "pricing",
            "payee",
            "early_end_credit",
            "sessions_enabled",
            "season_starts_on",
            "season_ends_on",
        ]
        widgets = {
            "pricing": forms.RadioSelect,
            # Rule 14: the whole field opens the picker; .pl-slot-date fixes the dark theme icon.
            "season_starts_on": forms.DateInput(
                attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
            ),
            "season_ends_on": forms.DateInput(
                attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
            ),
        }
        labels = {
            "closed_message": "Closed message",
            "requires_approval": "Needs approval",
            "min_duration_minutes": "Shortest reservation (minutes)",
            "max_duration_minutes": "Longest reservation (minutes)",
            "max_advance_days": "Booking horizon (days)",
            "max_active_reservations_per_member": "Upcoming reservations per member",
            "early_end_credit": "Members can end a reservation early and keep the unused time as credit",
            "sessions_enabled": "Sessions (Start and Stop)",
            "season_starts_on": "Season start",
            "season_ends_on": "Season end",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["reservations_open"].initial = not self.instance.is_closed
        self.fields["closed_message"].help_text = "Members see this while the equipment is not active."
        self.fields["requires_approval"].help_text = (
            "Every reservation waits for a manager to approve it before it is booked. "
            "A paid reservation is charged first and refunded in full if it is declined."
        )
        self.fields["min_duration_minutes"].help_text = "Half hour steps."
        self.fields["max_duration_minutes"].help_text = "Half hour steps."
        self.fields["max_advance_days"].help_text = ""
        self.fields["max_active_reservations_per_member"].help_text = ""
        self.fields["early_end_credit"].help_text = (
            "Once a reservation has started, its member can end it. The time left, rounded up to the "
            "half hour, becomes credit on this item. Nothing is refunded and no fee applies."
        )
        self.fields["sessions_enabled"].help_text = (
            "Members press Start Session at the machine and Stop Session when they are done, on the item's "
            "page or from its session QR code. On Stop, the time left, rounded up to the half hour, becomes "
            "credit here, the same as End Early."
        )
        self.fields["late_cancel_fee"].help_text = "In dollars."
        self.fields["season_starts_on"].help_text = ""
        self.fields["season_ends_on"].help_text = ""
        # Absent from a page drawn before the Pricing card (#749): the stored pricing stands.
        self.fields["pricing"].required = False
        # The card's example line follows the rate as it is typed (#749).
        self.fields["hourly_rate"].widget.attrs["x-model"] = "rate"
        if self.instance.hourly_rate_cents:
            self.fields["hourly_rate"].initial = _dollars_initial(self.instance.hourly_rate_cents)
        if self.instance.donation_minimum_cents:
            self.fields["donation_minimum"].initial = _dollars_initial(self.instance.donation_minimum_cents)
        if self.instance.donation_suggested_cents is not None:
            self.fields["donation_suggested"].initial = _dollars_initial(self.instance.donation_suggested_cents)
        self._setup_payee()

    #: The refusal for a Who gets paid pick that is not one of this item's managers (#749).
    PAYEE_NOT_A_MANAGER = "Pick one of this equipment's managers."

    def _setup_payee(self) -> None:
        """Who gets paid (#749): only this item's managers, by name, with "No one yet" first."""
        field = cast(forms.ModelChoiceField, self.fields["payee"])
        field.queryset = Member.objects.filter(equipment_staff_memberships__equipment=self.instance).order_by(
            "full_legal_name", "pk"
        )
        field.required = False
        field.label = "Who gets paid"
        field.empty_label = "No one yet"
        field.help_text = ""
        field.error_messages["invalid_choice"] = self.PAYEE_NOT_A_MANAGER
        field.widget.attrs["x-model"] = "payee"

    @property
    def payee_posted(self) -> bool:
        """Whether this POST carried the Who gets paid select: only a page drawn with it does."""
        return self.add_prefix("payee") in self.data

    @property
    def payee_tooltip(self) -> str:
        """The Who gets paid bubble: the picked manager's percent, then where the rest goes (#749)."""
        from billing.models import BillingSettings

        percent = BillingSettings.load().reservation_manager_percent.normalize()
        guild = self.instance.guild
        rest = f"the {guild.name} and Past Lives" if guild is not None else "Past Lives"
        return f"The person you pick gets {percent:f}% of each payment. The rest goes to {rest}."

    #: What each pricing option's sub line says on the Pricing card (#749).
    PRICING_HINTS: ClassVar[dict[str, str]] = {
        Equipment.Pricing.FREE: "Members reserve at no cost.",
        Equipment.Pricing.DONATION: "Members choose what they pay for each reservation.",
        Equipment.Pricing.HOURLY: "A rate per hour, charged for the time booked.",
    }

    @property
    def pricing_options(self) -> list[tuple[str, str, str]]:
        """``(value, label, hint)`` per pricing option, in order, for the card's radio row."""
        return [(value, str(label), self.PRICING_HINTS[value]) for value, label in Equipment.Pricing.choices]

    @property
    def pricing_posted(self) -> bool:
        """Whether this POST carried a pricing option: only a page drawn with the Pricing card does."""
        return self.data.get(self.add_prefix("pricing")) in Equipment.Pricing.values

    @property
    def pricing_value(self) -> str:
        """The picked option as the card draws it: the posted one on a failed save, else the stored one."""
        if self.pricing_posted:
            return str(self.data[self.add_prefix("pricing")])
        return str(self.instance.pricing)

    @property
    def hourly_example_total(self) -> str:
        """What the card's example, a 1 hour 30 minute reservation, costs at the shown rate: "$37.50", or ""."""
        rate = self["hourly_rate"].value()
        try:
            cents = int(Decimal(str(rate)) * 100) if rate not in (None, "") else 0
        except (ArithmeticError, ValueError):  # "abc" is an ArithmeticError, "NaN" a ValueError at int()
            cents = 0
        if cents <= 0:
            return ""
        example = Equipment(pricing=Equipment.Pricing.HOURLY, hourly_rate_cents=cents)
        return money_display(example.charge_cents_for(90))

    #: Posted beside the switch, so an unchecked box means "closed" only when the switch was on the page.
    #: A Manage page loaded before #731 posts no switch, and must not close the equipment on Save.
    SWITCH_MARKER = "reservations_open_shown"
    #: Posted by the Season card (#1095): a page drawn before it existed must not clear the dates on Save.
    SEASON_MARKER = "season_shown"

    SEASON_START_MISSING = "Set the season start too, or clear the end."
    SEASON_END_MISSING = "Set the season end too, or clear the start."
    SEASON_END_BEFORE_START = "The season must end after it starts."
    SEASON_NOT_HOURLY = (
        "A season can be free or donation based, not hourly. Pick another option or clear the season dates."
    )

    def save(self, commit: bool = True) -> Any:
        """Write the Active switch back as its inverse, ``is_closed``, when the switch was posted,
        and the picked pricing option's amounts in cents (#749)."""
        if self.SWITCH_MARKER in self.data:
            self.instance.is_closed = not self.cleaned_data["reservations_open"]
        pricing = self.cleaned_data["pricing"]
        self.instance.pricing = pricing
        if self.pricing_posted and pricing == Equipment.Pricing.HOURLY:
            self.instance.hourly_rate_cents = self.cleaned_data["hourly_rate_cents"]
        if self.pricing_posted and pricing == Equipment.Pricing.DONATION:
            self.instance.donation_minimum_cents = self.cleaned_data["donation_minimum_cents"]
            self.instance.donation_suggested_cents = self.cleaned_data["donation_suggested_cents"]
        return super().save(commit=commit)

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        minimum = cleaned.get("min_duration_minutes")
        maximum = cleaned.get("max_duration_minutes")
        if minimum is not None and (minimum < 30 or minimum % 30 != 0):
            self.add_error("min_duration_minutes", "Use half hour steps, starting at 30.")
        if maximum is not None and maximum % 30 != 0:
            self.add_error("max_duration_minutes", "Use half hour steps.")
        if minimum is not None and maximum is not None and maximum < minimum:
            self.add_error("max_duration_minutes", "The longest reservation cannot be shorter than the shortest.")
        horizon = cleaned.get("max_advance_days")
        if horizon is not None and horizon < 1:
            self.add_error("max_advance_days", "Use at least 1 day.")
        cap = cleaned.get("max_active_reservations_per_member")
        if cap is not None and cap < 1:
            self.add_error("max_active_reservations_per_member", "Use at least 1.")
        self._clean_pricing(cleaned)
        self._clean_season(cleaned)
        # End Early (#787) and Sessions (#1096) are saved only while Hourly is posted; otherwise the item keeps what it had.
        if not (self.pricing_posted and cleaned.get("pricing") == Equipment.Pricing.HOURLY):
            cleaned["early_end_credit"] = self.instance.early_end_credit
            cleaned["sessions_enabled"] = self.instance.sessions_enabled
        if not self.payee_posted:
            self.errors.pop("payee", None)
            cleaned["payee"] = self.instance.payee
        return cleaned

    def _keep_stored_season(self, cleaned: dict[str, Any]) -> None:
        """A POST from a page without the Season card keeps the stored dates, and Hourly cannot be saved onto them."""
        self.errors.pop("season_starts_on", None)
        self.errors.pop("season_ends_on", None)
        cleaned["season_starts_on"] = self.instance.season_starts_on
        cleaned["season_ends_on"] = self.instance.season_ends_on
        if self.instance.has_season and cleaned.get("pricing") == Equipment.Pricing.HOURLY:
            self.add_error("pricing", self.SEASON_NOT_HOURLY)

    def _clean_season(self, cleaned: dict[str, Any]) -> None:
        """The Season card (#1095): both dates or neither, the end after the start, never hourly, nothing in the way.

        New or changed dates are refused while upcoming bookings sit inside them, naming how
        many, since the season could never be reserved past them. A POST without the card keeps
        the stored dates.
        """
        if self.SEASON_MARKER not in self.data:
            self._keep_stored_season(cleaned)
            return
        if "season_starts_on" not in cleaned or "season_ends_on" not in cleaned:
            return  # A date that did not parse already carries its own error.
        starts_on = cleaned["season_starts_on"]
        ends_on = cleaned["season_ends_on"]
        if starts_on is None and ends_on is None:
            return
        if starts_on is None:
            self.add_error("season_starts_on", self.SEASON_START_MISSING)
            return
        if ends_on is None:
            self.add_error("season_ends_on", self.SEASON_END_MISSING)
            return
        if ends_on <= starts_on:
            self.add_error("season_ends_on", self.SEASON_END_BEFORE_START)
            return
        if cleaned.get("pricing") == Equipment.Pricing.HOURLY:
            self.add_error("pricing", self.SEASON_NOT_HOURLY)
        if (starts_on, ends_on) == (self.instance.season_starts_on, self.instance.season_ends_on):
            return
        inside = self.instance.season_bookings_inside(starts_on, ends_on)
        if inside:
            one = inside == 1
            self.add_error(
                "season_starts_on",
                f"{inside} upcoming reservation{'' if one else 's'} {'sits' if one else 'sit'} inside these dates. "
                f"Cancel {'it' if one else 'them'} first, or pick other dates.",
            )

    def _clean_pricing(self, cleaned: dict[str, Any]) -> None:
        """Check the picked option's own boxes (#749) and drop any refusal on a hidden one."""
        if not self.pricing_posted:
            cleaned["pricing"] = self.instance.pricing
            for name in ("hourly_rate", "donation_minimum", "donation_suggested"):
                self.errors.pop(name, None)
            return
        pricing = cleaned["pricing"]
        if pricing != Equipment.Pricing.HOURLY:
            self.errors.pop("hourly_rate", None)
        if pricing != Equipment.Pricing.DONATION:
            self.errors.pop("donation_minimum", None)
            self.errors.pop("donation_suggested", None)
        if pricing == Equipment.Pricing.HOURLY and "hourly_rate" in cleaned:
            rate = cleaned["hourly_rate"]
            if rate is None:
                self.add_error("hourly_rate", self.HOURLY_RATE_MISSING)
            elif not Decimal("1") <= rate <= Decimal("500"):
                self.add_error("hourly_rate", self.HOURLY_RATE_RANGE)
            else:
                cleaned["hourly_rate_cents"] = int(rate * 100)
        if pricing == Equipment.Pricing.DONATION:
            self._clean_donation(cleaned)

    def _clean_donation(self, cleaned: dict[str, Any]) -> None:
        """The orientation form's donation rules (#636): a minimum of $0 or at least $1, a suggestion above both."""
        floor = OrientationType.DONATION_FLOOR_CENTS
        ceiling = OrientationType.DONATION_CEILING_CENTS
        if "donation_minimum" in cleaned:
            minimum = cleaned["donation_minimum"]
            minimum_cents = 0 if minimum is None else int(minimum * 100)
            if minimum_cents < 0 or 0 < minimum_cents < floor:
                self.add_error(
                    "donation_minimum", f"Set the minimum to $0 or at least {OrientationType.dollars(floor)}."
                )
            elif minimum_cents > ceiling:
                self.add_error("donation_minimum", OrientationType.DONATION_CEILING_MESSAGE)
            else:
                cleaned["donation_minimum_cents"] = minimum_cents
        if "donation_suggested" in cleaned and "donation_minimum_cents" in cleaned:
            suggested = cleaned["donation_suggested"]
            suggested_cents = None if suggested is None else int(suggested * 100)
            lowest = max(cleaned["donation_minimum_cents"], floor)
            if suggested_cents is not None and suggested_cents < lowest:
                self.add_error(
                    "donation_suggested",
                    f"Set the suggestion to at least {OrientationType.dollars(lowest)}, or leave it blank.",
                )
            elif suggested_cents is not None and suggested_cents > ceiling:
                self.add_error("donation_suggested", OrientationType.DONATION_CEILING_MESSAGE)
            else:
                cleaned["donation_suggested_cents"] = suggested_cents


class SpaceUseFields(forms.Form):
    """The space still open checkbox and its note, for a booking a service function makes (#512 part 4).

    The label, help and length come from :class:`EquipmentReservation`'s own columns, so they read
    the same as on every ModelForm that carries them.
    """

    space_open = EquipmentReservation._meta.get_field("space_open").formfield(required=False)
    space_note = EquipmentReservation._meta.get_field("space_note").formfield(required=False)

    def space(self) -> SpaceUse:
        """What the booker said about the space, for ``reserve()``, the checkout or ``block_time()``."""
        return SpaceUse(open=self.cleaned_data["space_open"], note=self.cleaned_data["space_note"])


class CreditChoice(NamedTuple):
    """The Book a Time confirm's credit boxes (#1490 part 7): hours on the item, dollar credit, and the dollars shown."""

    use_hours: bool
    use_dollars: bool
    dollars_expected: int


class EquipmentReservationForm(SpaceUseFields, forms.Form):
    """The Book a Time POST — an ISO start from the computed select, a duration, a purpose.

    Format validation only; every domain check (grid, hours, limits, overlap, blockers)
    lives in ``Equipment.ensure_reservable`` under the reserve() lock, so the form can
    never drift from the engine.
    """

    starts_at = forms.CharField()
    duration_minutes = forms.IntegerField(min_value=1)
    purpose = forms.CharField(max_length=140, required=False)
    # Donation based equipment (#749): the member's amount in dollars, read by amount_cents().
    amount = forms.CharField(max_length=12, required=False)
    # The credit minutes the page showed (#787); a page from before credit sends none, read as 0.
    credit_shown = forms.IntegerField(min_value=0, required=False)

    # The confirm's credit boxes (#1490 part 7): "1" ticked, "0" unticked. A page from before them sends
    # neither, which reads as its own rules: hours credit always on, no dollar credit.
    use_hours = forms.CharField(max_length=1, required=False)
    use_dollars = forms.CharField(max_length=1, required=False)
    # The dollar credit, in cents, the confirm showed coming off; the booking is refused if it changed since.
    dollars_shown = forms.IntegerField(min_value=0, required=False)

    def clean_credit_shown(self) -> int:
        """The shown credit in minutes, 0 when the page sent none."""
        return self.cleaned_data["credit_shown"] or 0

    def credit_choice(self) -> CreditChoice:
        """Which credit the member ticked and the dollars the page showed coming off (#1490 part 7)."""
        use_dollars = self.cleaned_data["use_dollars"] == "1"
        return CreditChoice(
            use_hours=self.cleaned_data["use_hours"] != "0",
            use_dollars=use_dollars,
            dollars_expected=(self.cleaned_data["dollars_shown"] or 0) if use_dollars else 0,
        )

    def amount_cents(self) -> int | None:
        """The entered donation in cents, or ``None`` when none was sent; whether it is allowed is the equipment's call.

        Raises:
            EquipmentError: When the amount is not a dollar figure in whole cents.
        """
        raw = self.cleaned_data["amount"].strip().removeprefix("$")
        if not raw:
            return None
        try:
            dollars = Decimal(raw)
            exact = dollars.is_finite() and dollars == dollars.quantize(Decimal("0.01"))
        except ArithmeticError:
            exact = False
        if not exact:
            raise EquipmentError("Enter the amount in dollars, like 10 or 12.50.")
        return int(dollars * 100)

    def clean_starts_at(self) -> Any:
        from django.utils.dateparse import parse_datetime

        parsed = parse_datetime(self.cleaned_data["starts_at"])
        if parsed is None or timezone.is_naive(parsed):
            raise forms.ValidationError("Please pick one of the listed times.")
        return parsed


class EquipmentManagerCancelForm(forms.Form):
    """The manage panel's reason-required cancel (spec §7.4), and the reason a decline needs (#748)."""

    # CharField strips by default, so a whitespace-only reason already fails required —
    # no extra clean needed; the model's ValueError guard stays the loud backstop.
    reason = forms.CharField(
        max_length=300,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Why is this being cancelled?"}),
        label="Reason",
        error_messages={"required": "Please tell the member why."},
    )


class EquipmentBlockForm(SpaceUseFields, forms.Form):
    """The manage tab's Block Time card (#657): a date, a start and end on the half hour grid, a reason.

    Shape only; every domain check (manager, past, overlap) is ``Equipment.ensure_blockable``
    under the ``block_time()`` lock. ``cleaned_data`` carries aware ``starts_at`` and ``ends_at``.
    """

    date = forms.DateField(
        label="Date",
        widget=forms.DateInput(
            # Rule 14: the whole field opens the picker; .pl-slot-date fixes the dark theme icon.
            attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
        ),
    )
    start_time = forms.ChoiceField(choices=equipment_hour_choices(), initial="09:00", label="Start")
    end_time = forms.ChoiceField(choices=equipment_hour_choices(), initial="12:00", label="End")
    reason = forms.CharField(
        max_length=80,
        label="Reason",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Orientation, maintenance"}),
        help_text="Members see it on the schedule as Held · reason.",
        error_messages={"required": "Please give a reason members will see on the schedule."},
    )

    def clean_start_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["start_time"])

    def clean_end_time(self) -> time:
        return _parse_time_choice(self.cleaned_data["end_time"])

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        day = cleaned.get("date")
        start = cleaned.get("start_time")
        end = cleaned.get("end_time")
        if day is None or start is None or end is None:
            return cleaned
        if end <= start:
            self.add_error("end_time", "The end time must be after the start time.")
            return cleaned
        cleaned["starts_at"] = timezone.make_aware(datetime.combine(day, start))
        cleaned["ends_at"] = timezone.make_aware(datetime.combine(day, end))
        return cleaned


#: How the guide (#1952) and the event form post a date and time.
LOCAL_DATETIME_FORMATS = ["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"]


class RoomReservationForm(SpaceUseFields, forms.Form):
    """The guide's reservation of a room or space (#1952): which one, when, and what for.

    Shape only. ``rooms`` is what this person may reserve, so naming another is refused here; hours, limits and
    overlaps are the booking services', under their lock. The times are posted as the event form posts them.
    """

    item = forms.ModelChoiceField(
        queryset=Equipment.objects.none(),
        label="Location",
        error_messages={
            "required": "Pick a room or space.",
            "invalid_choice": "You can't reserve that one. Pick another.",
        },
    )
    starts_at = forms.DateTimeField(
        input_formats=LOCAL_DATETIME_FORMATS, error_messages={"required": "Pick a date and a start time."}
    )
    ends_at = forms.DateTimeField(
        input_formats=LOCAL_DATETIME_FORMATS, error_messages={"required": "Pick an end time."}
    )
    purpose = forms.CharField(
        max_length=80,
        label="What is it for?",
        help_text="Members see this on the Calendar.",
        error_messages={"required": "Say what it is for."},
    )

    #: The line under the guide's Space switch, for an event as well.
    SPACE_HINT: ClassVar[str] = "Off means you have the room to yourselves."

    def __init__(self, *args: Any, rooms: QuerySet[Equipment], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        cast(forms.ModelChoiceField, self.fields["item"]).queryset = rooms
        self.fields["space_open"].help_text = self.SPACE_HINT

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        starts, ends = cleaned.get("starts_at"), cleaned.get("ends_at")
        if starts and ends and ends <= starts:
            self.add_error("ends_at", "End time must be after the start.")
        return cleaned


class EquipmentCreditForm(forms.Form):
    """The manage tab's Give Credit card (#787): a member, the hours, an optional note.

    The member picker is a text input over a ``<datalist>`` of active members, matched exactly,
    the way the Record Orientation picker works: a member is labelled by display name, with
    their member number after it when two share one. Shape only; who may give credit, on
    what, is ``membership.equipment.grant_credit`` under the equipment lock.
    ``cleaned_data`` carries the ``Member`` and whole ``minutes``.
    """

    #: The datalist the Member input reads.
    MEMBER_LIST_ID = "equip-credit-member-options"

    member = forms.CharField(
        label="Member",
        max_length=200,
        widget=forms.TextInput(
            attrs={"list": MEMBER_LIST_ID, "autocomplete": "off", "placeholder": "Start typing a name"}
        ),
        error_messages={"required": "Pick a member from the list."},
    )
    hours = forms.DecimalField(
        label="Hours",
        min_value=Decimal("0.5"),
        max_value=Decimal("100"),
        step_size=Decimal("0.5"),
        decimal_places=1,
        widget=forms.NumberInput(attrs={"step": "0.5", "min": "0.5", "max": "100", "inputmode": "decimal"}),
        error_messages={"step_size": "Use half hour steps, like 1.5 or 2."},
    )
    note = forms.CharField(
        label="Note (optional)",
        max_length=140,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Shop storage cabinet project"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        labels = member_picker_labels(
            Member.objects.filter(status=Member.Status.ACTIVE).without_hidden().order_by("full_legal_name", "pk")
        )
        self.member_options: list[str] = list(labels)
        self._members_by_label: dict[str, Member] = member_picker_lookup(labels)

    def clean_member(self) -> Member:
        picked = self._members_by_label.get(member_picker_key(self.cleaned_data["member"]))
        if picked is None:
            raise forms.ValidationError("Pick a member from the list.")
        return picked

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        hours = cleaned.get("hours")
        if hours is not None:
            cleaned["minutes"] = int(hours * 60)
        return cleaned


class EquipmentCreditUnusedForm(forms.Form):
    """The Credit Unused Time modal on a booking row (#787): half hour steps up to what is left, and a note.

    ``limit_minutes`` is the booking's length less what was already credited from it, so the
    choices never offer more than the booking could give back. ``cleaned_data["minutes"]`` is
    the pick in minutes.
    """

    minutes = forms.TypedChoiceField(label="Hours", coerce=int)
    note = forms.CharField(
        label="Note (optional)",
        max_length=140,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Finished two hours early"}),
    )

    def __init__(self, *args: Any, limit_minutes: int, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        steps = range(Equipment.RESERVATION_SNAP_MINUTES, limit_minutes + 1, Equipment.RESERVATION_SNAP_MINUTES)
        field = cast(forms.TypedChoiceField, self.fields["minutes"])
        field.choices = [(minutes, duration_label(minutes)) for minutes in steps]


class SlotSpaceForm(forms.ModelForm):
    """One upcoming slot's space still open checkbox and note, from the guild's Upcoming Times list (#512 part 4).

    Slots have no edit form; this sets the two fields on any of them, a time made from a member's
    request or carved out of an open window included. Prefixed by the slot, so many render on one page.
    """

    class Meta:
        model = OrientationSlot
        fields = ["space_open", "space_note"]

    @classmethod
    def for_slot(cls, slot: OrientationSlot, data: Any = None) -> SlotSpaceForm:
        """The form for ``slot``, bound to ``data`` when given."""
        return cls(data, instance=slot, prefix=f"slot-space-{slot.pk}")


class EquipmentOrientationSlotForm(forms.ModelForm):
    """Add a one-off orientation time from the equipment manage panel's Orientation tab.

    Mirrors :class:`OrientationSlotForm` minus the orientor picker — equipment slots
    are always "any manager" (the no-per-orientor-machinery decision). The view
    stamps ``guild=None`` (implicit) and ``source=MANUAL``.
    """

    date = forms.DateField(
        label="Date",
        widget=forms.DateInput(
            # Rule 14: the whole field opens the picker, and .pl-slot-date inverts the
            # black picker icon on the dark theme (reset under the light theme).
            attrs={"type": "date", "class": "pl-slot-date", "onclick": "try { this.showPicker() } catch (e) {}"}
        ),
    )
    start_time = forms.ChoiceField(choices=half_hour_time_choices(required=True), label="Start time")
    duration_minutes = forms.TypedChoiceField(
        coerce=int, choices=_SLOT_DURATION_CHOICES, initial="60", label="Duration"
    )
    orientation_type = forms.ModelChoiceField(
        queryset=OrientationType.objects.none(),
        label="Orientation",
        empty_label=None,
        widget=PricedTypeSelect,
    )
    orienter = forms.ModelChoiceField(
        queryset=Member.objects.none(),
        required=False,
        label="Runs with",
        empty_label="Any manager",
    )

    class Meta:
        model = OrientationSlot
        fields = ["seats", "location", "space_open", "space_note"]

    def __init__(
        self,
        *args: Any,
        equipment: Equipment,
        acting_member: Member | None = None,
        lock_to_acting: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._equipment = equipment
        self._acting_member = acting_member
        self._lock_to_acting = lock_to_acting
        add_price_terms_fields(self, PriceTerms())
        type_field = cast(forms.ModelChoiceField, self.fields["orientation_type"])
        type_field.queryset = equipment.owned_orientation_types.active()
        type_field.error_messages["invalid_choice"] = "Pick one of this equipment's orientations."
        first_type = equipment.owned_orientation_types.active().first()
        if first_type is not None:
            type_field.initial = first_type.pk
            self.fields["seats"].initial = first_type.default_seats
            if first_type.default_location:
                self.fields["location"].initial = first_type.default_location
        # Runs with: this tool's orientors plus "Any manager"; a plain manager is fixed to
        # themselves. Mirrors the guild slot form, which offers ``leadership_members()``.
        manager_ids = {member.pk for member in equipment.orienter_members()}
        orienter_field = cast(forms.ModelChoiceField, self.fields["orienter"])
        orienter_field.queryset = Member.objects.filter(pk__in=manager_ids).order_by("full_legal_name")
        orienter_field.error_messages["invalid_choice"] = "Pick someone who manages this equipment."
        if acting_member is not None and acting_member.pk in manager_ids:
            orienter_field.initial = acting_member.pk
        if lock_to_acting:
            orienter_field.widget = forms.HiddenInput()

    def clean_orienter(self) -> Member | None:
        if self._lock_to_acting:
            # Plain managers add slots for themselves only, whatever the POST carried.
            return self._acting_member
        return cast("Member | None", self.cleaned_data.get("orienter"))

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        self.terms = clean_price_terms(self, cleaned.get("orientation_type"), PriceTerms())
        day = cleaned.get("date")
        start_raw = cleaned.get("start_time")
        duration = cleaned.get("duration_minutes")
        if day and start_raw and duration:
            starts_at = timezone.make_aware(datetime.combine(day, _parse_time_choice(start_raw)))
            ends_at = starts_at + timedelta(minutes=duration)
            if starts_at <= timezone.now():
                self.add_error("date", "Pick a time in the future.")
            elif OrientationSlot.objects.filter(
                orientation_type__equipment=self._equipment,
                is_cancelled=False,
                starts_at__lt=ends_at,
                ends_at__gt=starts_at,
            ).exists():
                # The machine is the scarce resource: no two orientation times on one
                # tool may overlap, whatever their type (equipment-orientation-hours decision 8).
                self.add_error("start_time", "That time overlaps another orientation time on this tool.")
            else:
                cleaned["starts_at"] = starts_at
                cleaned["ends_at"] = ends_at
        return cleaned

    def save(self, commit: bool = True) -> OrientationSlot:
        slot = cast(OrientationSlot, super().save(commit=False))
        slot.starts_at = self.cleaned_data["starts_at"]
        slot.ends_at = self.cleaned_data["ends_at"]
        slot.orientation_type = self.cleaned_data["orientation_type"]
        slot.orienter = self.cleaned_data["orienter"]
        slot.terms = self.terms
        if commit:
            slot.save()
        return slot


class EquipmentStaffAddForm(forms.Form):
    """The manage panel's "+ Add Manager" form — grants one member a manager role."""

    member = forms.ModelChoiceField(queryset=Member.objects.none(), label="Member")

    def __init__(self, *args: Any, equipment: Equipment | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._equipment: Equipment | None = equipment
        cast(forms.ModelChoiceField, self.fields["member"]).queryset = (
            Member.objects.active().without_hidden().order_by("full_legal_name")
        )

    def clean_member(self) -> Member:
        member = cast(Member, self.cleaned_data["member"])
        if self._equipment is not None and self._equipment.staff_memberships.filter(member=member).exists():
            raise forms.ValidationError("They already manage this equipment.")
        return member


class EquipmentReserveAccessForm(forms.ModelForm):
    """The manage page's Who Can Reserve card (#1952): one of the three :class:`Equipment.ReserveAccess` choices.

    ``lists_approved`` says whether the viewer gets the Approved Members card, which the middle choice's hint
    points at.
    """

    class Meta:
        model = Equipment
        fields = ["who_can_reserve"]
        widgets = {"who_can_reserve": forms.RadioSelect}

    def __init__(self, *args: Any, lists_approved: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        access = Equipment.ReserveAccess
        cast(forms.ChoiceField, self.fields["who_can_reserve"]).choices = [
            (access.OWNING_GUILD, self.instance.owning_guild_label),
            (access.APPROVED, access.APPROVED.label),
            (access.EVERYONE, access.EVERYONE.label),
        ]
        self.choice_hints: dict[str, str] = {
            access.OWNING_GUILD: "Other members see it and its schedule, but can't reserve it.",
            access.APPROVED: (
                "Approved members are the people listed below."
                if lists_approved
                else "Approved members are the people who hold the Can reserve locations permission."
            ),
            access.EVERYONE: "Any active member can reserve it.",
        }


class ApprovedReserverAddForm(forms.Form):
    """+ Add a Member on the Approved Members card (#1952): gives one member "Can reserve locations", nothing else.

    The house member picker (``inquiryMemberPicker``) over the active members who do not hold it yet.
    """

    MEMBER_LIST_ID = "approved-reserver-members"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from hub.cubby_forms import member_picker_field

        # Its own ids: the Staff tab's add form on the same page already has an id_member.
        kwargs.setdefault("auto_id", "id_reserver_%s")
        super().__init__(*args, **kwargs)
        self.fields["member"] = member_picker_field(self.MEMBER_LIST_ID)
        labels = member_picker_labels(
            Member.objects.active()
            .without_hidden()
            .exclude(admin_capabilities__capability=AdminCapability.Capability.RESERVE_LOCATIONS)
            .order_by("full_legal_name", "pk")
        )
        self.member_options = [(label, f"Member #{member.pk}") for label, member in labels.items()]
        self._members_by_label = member_picker_lookup(labels)

    def clean_member(self) -> Member:
        picked = self._members_by_label.get(member_picker_key(self.cleaned_data["member"]))
        if picked is None:
            raise forms.ValidationError("Pick a member from the list.")
        return picked


# --- Member wiki (spec A, PR A3) -------------------------------------------------------
#
# The wiki's page forms are plain ``forms.Form``s and NOT ``ModelForm``s on purpose. A
# ModelForm's ``_post_clean`` writes the submitted values onto ``self.instance`` during
# ``is_valid()``, so by the time the view called ``page.apply_edit(...)`` the "before"
# snapshot it writes to ``WikiRevision`` would already be the "after" — the revision table
# would hold every version except the ones anybody wants to restore.


#: The kinds a new page may be written as: a File or document page is made by Upload A File, never
#: written (#1532). The New Page form and the API's create (``membership/api_views.py``) both offer these.
WIKI_WRITABLE_KIND_CHOICES = [choice for choice in WikiPage.Kind.choices if choice[0] != WikiPage.Kind.DOCUMENT]


class WikiPageCreateForm(forms.Form):
    """The New Page form: two required fields, both pre-filled from context.

    The visible labels deliberately are not the field names. "Scope" and "Kind" are what
    the columns are called; a member filing their first page is answering a question, not
    populating a column, and the Kind choice labels already read that way.
    """

    title = forms.CharField(
        max_length=200,
        label="Title",
        help_text="What would you type into search to find this?",
    )
    guild = forms.ModelChoiceField(
        queryset=Guild.objects.none(),
        required=False,
        label="Who is this for?",
        empty_label="Everyone (space wide)",
        help_text="Pick a guild if this only makes sense inside one. Otherwise leave it for everyone.",
    )
    kind = forms.ChoiceField(
        choices=WIKI_WRITABLE_KIND_CHOICES,
        label="What kind of page is this?",
        help_text="You can change your mind later.",
    )
    body = forms.CharField(
        required=False,
        label="The page",
        widget=PageContentEditorWidget(markdown_profile="wiki", toolbar="wiki"),
    )

    def __init__(self, *args: Any, scope_guilds: list[Guild] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        guilds = scope_guilds or []
        cast(forms.ModelChoiceField, self.fields["guild"]).queryset = Guild.objects.filter(
            pk__in=[guild.pk for guild in guilds]
        ).order_by("name")

    def clean_title(self) -> str:
        """Refuse a title whose slug would claim one of the fixed ``/wiki/`` segments.

        The model's dedupe loop already treats a reserved value as taken, so nothing can
        actually land on ``/wiki/p/edit/`` — but silently filing "Edit" at ``edit-2`` is a
        worse answer than asking for another title. Named ``clean_title`` and not
        ``clean_slug`` because the form has no slug field: the slug is derived, and the
        member can only fix the thing they typed.
        """
        title = cast(str, self.cleaned_data["title"]).strip()
        if slugify(title) in RESERVED_WIKI_SLUGS:
            raise forms.ValidationError("That name is reserved. Pick another title.")
        return title

    def clean_body(self) -> str:
        """Sanitize the editor's HTML under the wiki profile before it is ever stored."""
        return sanitize_wiki_submission(cast(str, self.cleaned_data["body"]))


class WikiPageForm(forms.Form):
    """The Edit form. Same two content fields, plus a moderator-only Equipment link."""

    title = forms.CharField(
        max_length=200,
        label="Title",
        help_text="What would you type into search to find this?",
    )
    body = forms.CharField(
        required=False,
        label="The page",
        widget=PageContentEditorWidget(markdown_profile="wiki", toolbar="wiki"),
    )
    equipment = forms.ModelChoiceField(
        queryset=Equipment.objects.none(),
        required=False,
        label="Equipment",
        empty_label="Not about a specific tool",
        help_text="Links this page to the tool's official block and to its QR sticker.",
    )
    guide_for = forms.ChoiceField(
        required=False,
        label="Guide For",
        help_text="Shows this page on that permission's Guide tab, in place of any page picked before.",
    )

    def __init__(self, *args: Any, page: WikiPage, can_moderate: bool = False, **kwargs: Any) -> None:
        kwargs.setdefault("initial", {})
        kwargs["initial"] = {
            "title": page.title,
            "body": page.body,
            "equipment": page.equipment,
            "guide_for": page.guide_for,
            **kwargs["initial"],
        }
        super().__init__(*args, **kwargs)
        # Only an existing page has anywhere to put an uploaded photo, so only the edit form
        # hands the editor an upload endpoint. On the create form the same image button says
        # "Save the page first, then add photos." rather than silently doing nothing.
        self.fields["body"].widget.upload_url = reverse("hub_wiki_image_upload", args=[page.slug])
        if can_moderate:
            cast(forms.ModelChoiceField, self.fields["equipment"]).queryset = Equipment.objects.active().order_by(
                "name"
            )
        else:
            # A member never sees this field at all — the hand-fix for a mis-seeded
            # equipment link is a moderator's tool, not a page-editing affordance.
            del self.fields["equipment"]
        # Guide For (#1167): which permission's Guide tab shows this page. Space wide pages only, so
        # the moderator here is an admin; a guild page never becomes a permission's guide.
        if can_moderate and page.guild_id is None:
            cast(forms.ChoiceField, self.fields["guide_for"]).choices = [
                ("", "Not a permission's guide"),
                *[(key, label) for key, label in SetupPermission.choices if spec_for(key) is not None],
            ]
        else:
            del self.fields["guide_for"]

    def clean_title(self) -> str:
        """Same reserved-name guard as the create form; the slug itself never changes."""
        title = cast(str, self.cleaned_data["title"]).strip()
        if slugify(title) in RESERVED_WIKI_SLUGS:
            raise forms.ValidationError("That name is reserved. Pick another title.")
        return title

    def clean_body(self) -> str:
        """Sanitize the editor's HTML under the wiki profile before it is ever stored."""
        return sanitize_wiki_submission(cast(str, self.cleaned_data["body"]))


class WikiPageApiEditForm(WikiPageForm):
    """The FOG API's ``PATCH /api/v1/wiki/<pk>/`` (#1567): the Edit form's checks, one field at a time.

    A field left out of the request keeps the page's saved value. The body is the one that
    matters: re-cleaning a saved body would turn an older Markdown page into escaped text, so
    an omitted body is handed back exactly as stored. ``note`` is the history line
    :meth:`WikiPage.apply_edit` records.
    """

    note = forms.CharField(
        max_length=200,
        required=False,
        help_text="A short line for the page's history, e.g. 'Diagrams added'.",
    )

    def __init__(self, data: dict[str, Any] | QueryDict, *, page: WikiPage) -> None:
        self._page = page
        self._body_sent = "body" in data
        merged = data.copy()
        merged.setdefault("title", page.title)
        super().__init__(merged, page=page)

    def clean_body(self) -> str:
        """The sent body cleaned as the editor cleans it, or the saved body when none was sent."""
        if not self._body_sent:
            return self._page.body
        return super().clean_body()


class IgnorableRowFormMixin:
    """A list-editor row the formset is going to discard, and must therefore not judge.

    ``ModelForm.full_clean`` runs ``_post_clean`` AFTER ``clean()``, and ``_post_clean``
    re-runs model validation and re-adds its own errors — so a row whose errors ``clean()``
    just cleared came back carrying "This field cannot be blank." and, worse, the raw
    ``Constraint "ck_wikiattach_file_xor_url" is violated.`` The save still worked (a
    DELETE-marked form is skipped), but when the submission failed for some OTHER reason
    the bound formset re-rendered and printed that constraint name at the member.

    Rows marked ignorable skip ``_post_clean`` entirely: nothing reads their instance,
    because the formset never saves them.

    **List this mixin BEFORE ``forms.ModelForm`` in the bases.** Reversed, ``_post_clean``
    resolves to ``BaseModelForm``'s and the override never runs — the mixin would silently
    do nothing and the constraint name would come back.
    """

    _row_is_ignored = False

    def ignore_row(self, cleaned: dict[str, Any]) -> dict[str, Any]:
        """Mark this row discarded: clear its errors, flag it, and set ``DELETE``."""
        self._row_is_ignored = True
        self.errors.clear()  # type: ignore[attr-defined]
        cleaned["DELETE"] = True
        return cleaned

    def _post_clean(self) -> None:
        if self._row_is_ignored:
            return
        super()._post_clean()  # type: ignore[misc]


class WikiPageFactForm(IgnorableRowFormMixin, forms.ModelForm):
    """One Quick Answers row.

    A row carrying a label and no answer is an unanswered prompt, not an error: the
    machine seeder writes exactly that shape, and without this every prompt the member
    left alone would fail its required ``value`` and block Save — the exact FRONTEND.md
    Rule 11 bug, arriving through the back door. (The create form stopped seeding prompt
    rows of its own; the seeder's are the ones that still reach an editor.)

    **Blanking a SAVED row's answer therefore deletes that row, deliberately**, and this
    is the one place it is written down. Unlike :class:`WikiAttachmentForm` there is no
    ``not self.instance.pk`` guard, because the equipment seeder writes label-only rows
    (``facts=[(prompt, "") for prompt in ...]``) and every one of them is a *saved* row
    with a blank value — so the guard would either block Save on prompts the member never
    touched, or leave permanently empty rows in the page's two-column summary. A Quick
    Answers row IS its answer; the label on its own is a prompt, not a fact. The residual
    cost is that clearing an answer to retype it and then saving loses the label too,
    which is what the row's real Delete button is for.
    """

    class Meta:
        model = WikiPageFact
        fields = ["label", "value", "sort_order"]
        widgets = {"sort_order": forms.HiddenInput()}
        # NOT "Question". These rows render on the page as a two-column key/value table,
        # and most of them are a topic rather than a sentence ending in "?" — the starter
        # prompts used to seed rows reading "Question: Tools needed", which is not one.
        labels = {"label": "Topic", "value": "Answer"}
        help_texts = {
            "label": "Two or three words, or a real question. 'Blade', 'Max width'.",
            "value": "Short enough to read at a glance.",
        }

    def clean(self) -> dict[str, Any]:
        # Read the RAW submitted answer, not cleaned_data: a value that failed its own
        # validation (too long, say) is missing from cleaned_data too, and treating that as
        # a skipped prompt would silently discard the row instead of telling the member.
        if cast(str, self.data.get(self.add_prefix("value")) or "").strip():
            return cast(dict[str, Any], super().clean())
        return self.ignore_row(cast(dict[str, Any], super().clean()))


WIKI_MAX_FACTS = 8
"""The brief's 4-8 target, enforced where the member can see it rather than in a comment."""


class BaseWikiPageFactFormSet(forms.BaseModelFormSet):
    """Formset-level rules for Quick Answers: no duplicate labels, at most eight rows."""

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        labels: list[str] = []
        for form in self.forms:
            cleaned = getattr(form, "cleaned_data", None)
            # A row the member never filled in marks itself DELETE in its own clean(), and a
            # row with a blank label failed its required check and short-circuited above —
            # so anything still standing here carries a real label. cleaned["label"] and not
            # .get(): a missing key would be a bug, and it should say so rather than count
            # an empty string as a duplicate.
            if cleaned and not cleaned.get("DELETE"):
                labels.append(cast(str, cleaned["label"]).strip())
        seen: set[str] = set()
        for label in labels:
            if label.lower() in seen:
                raise forms.ValidationError(f"You have two answers called '{label}'. Rename one.")
            seen.add(label.lower())
        if len(labels) > WIKI_MAX_FACTS:
            raise forms.ValidationError("Quick answers work best short. Keep it to eight.")


def wiki_fact_formset_class(extra: int = 0) -> Any:
    """The Quick Answers formset, with ``extra`` rows for the ones a resumed draft holds.

    A model formset renders ``initial_form_count() + extra`` rows, which is ``0 + 0`` on a
    page that does not exist yet — so a create-mode draft carrying rows needs ``extra`` to
    match, or every one of them is silently dropped. Everything else passes nothing and
    gets Rule 11's ``extra=0``: no perpetual blank row, and nothing to delete before you
    can write.
    """
    return forms.modelformset_factory(
        WikiPageFact,
        form=WikiPageFactForm,
        formset=BaseWikiPageFactFormSet,
        extra=extra,
        can_delete=True,
    )


class WikiAttachmentForm(IgnorableRowFormMixin, forms.ModelForm):
    """One file OR link row. The label is required, because it is the whole value."""

    class Meta:
        model = WikiAttachment
        fields = ["label", "file", "url", "sort_order"]
        # Deliberately NOT forms.FileInput here. The project overrides ClearableFileInput
        # (templates/django/forms/widgets/clearable_file_input.html, via FORM_RENDERER =
        # TemplatesSetting) with a thumbnail plus a "Remove" button over a hidden checkbox —
        # so this field already renders well inside the row's upload zone, and swapping the
        # widget would drop the current-file preview and the only way to turn a file row
        # back into a link row. The raw <input type="file"> is hidden by CSS instead, on
        # .cls-image-upload-zone itself.
        widgets = {"sort_order": forms.HiddenInput()}
        labels = {"label": "Name", "file": "File", "url": "Link"}
        help_texts = {
            "label": "One line. 'Blade change steps' beats 'scan_0034'.",
            "url": "Paste a link instead of uploading, if it lives somewhere else.",
        }
        error_messages = {"label": {"required": "Give it a one line name so people know what it is."}}

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        label = cast(str, cleaned.get("label") or "").strip()
        uploaded = cleaned.get("file")
        url = cast(str, cleaned.get("url") or "").strip()
        if not self.instance.pk and not label and not uploaded and not url:
            # A cloned row the member added and then abandoned. It must never block Save,
            # and it must never leak the XOR check constraint's name into the page.
            return self.ignore_row(cleaned)
        if uploaded and url:
            raise forms.ValidationError("Pick a file or paste a link, not both.")
        if not uploaded and not url:
            raise forms.ValidationError("Add a file or a link.")
        return cleaned


WikiAttachmentFormSet = forms.modelformset_factory(
    WikiAttachment,
    form=WikiAttachmentForm,
    extra=0,
    can_delete=True,
)
"""Attachments have no starter prompts, so ``extra=0`` in both modes (Rule 11)."""


class WikiQuickPhotoForm(forms.Form):
    """The thirty-second contribution: one photo or file and one line saying what it is.

    Takes a document as well as a photo since #1532: ``validate_wiki_upload`` is the whole
    gate, a photo lands in the page's grid and a document in its file list, as the editor's
    Files And Photos list already splits them. The field keeps its ``photo`` name so the
    endpoint and its specs read the same.
    """

    photo = forms.FileField(
        label="Photo or file",
        validators=[validate_wiki_upload],
        error_messages={"required": "Pick a photo or a file first."},
    )
    caption = forms.CharField(
        max_length=200,
        label="Caption",
        help_text="What are we looking at?",
        error_messages={"required": "Say what it is."},
    )


class WikiUploadForm(forms.Form):
    """Upload A File (#1532): a file, a title, and where it belongs, which become one page.

    The scope is a plain choice over the guilds :func:`editable_wiki_scopes` returned, built
    from that list rather than a queryset so rendering it costs no query of its own. A guild
    outside them fails as ``invalid_choice``, which the view answers with a 403. The title is
    cleaned exactly as the New Page form cleans it.
    """

    file = forms.FileField(
        label="File",
        validators=[validate_wiki_upload],
        error_messages={"required": "Choose a file first."},
    )
    title = forms.CharField(
        max_length=200,
        label="Title",
        help_text="What would you type into search to find this? Filled in from the file name. "
        "Change it if that is not what people call it.",
    )
    guild = forms.ChoiceField(
        required=False,
        label="Where it belongs",
        help_text="Your guilds, or space wide. It shows up in that wiki and in search.",
        error_messages={"invalid_choice": "You can only file it in a guild you have joined."},
    )

    def __init__(
        self,
        *args: Any,
        scope_guilds: Sequence[Guild] = (),
        may_create_space_wide: bool = False,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("prefix", "upload")
        super().__init__(*args, **kwargs)
        self._scope = {str(guild.pk): guild for guild in scope_guilds}
        choices = [(key, guild.name) for key, guild in self._scope.items()]
        if may_create_space_wide:
            choices.insert(0, ("", "Space wide (the whole makerspace)"))
        field = cast(forms.ChoiceField, self.fields["guild"])
        field.choices = choices
        field.required = not may_create_space_wide

    def clean_title(self) -> str:
        """The New Page form's reserved slug guard, on the same stripped title."""
        title = cast(str, self.cleaned_data["title"]).strip()
        if slugify(title) in RESERVED_WIKI_SLUGS:
            raise forms.ValidationError("That name is reserved. Pick another title.")
        return title

    def clean_guild(self) -> Guild | None:
        """The chosen guild, or None for space wide. The choice list already refused any other."""
        key = cast(str, self.cleaned_data["guild"])
        return self._scope[key] if key else None

    @property
    def refused_foreign_guild(self) -> bool:
        """True when the only answer is a 403: the member named a guild they may not file in."""
        return self.has_error("guild", "invalid_choice")


class WikiQuickTipForm(forms.Form):
    """One or two sentences, appended under a stable "Tips From Members" heading."""

    tip = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 4}),
        label="Your tip",
        help_text="One or two sentences. What do you wish someone had told you?",
        max_length=1000,
        error_messages={"required": "Write a sentence first."},
    )

    def clean(self) -> dict[str, Any]:
        """Escape the tip and wrap it as one paragraph.

        Escaping rather than sanitizing: a tip is plain typed text, so there is no markup
        to preserve and nothing to decide about. ``tip_html`` is what the view hands to
        ``WikiPage.add_tip``.
        """
        cleaned = cast(dict[str, Any], super().clean())
        tip = cast(str, cleaned.get("tip") or "").strip()
        if tip:
            cleaned["tip_html"] = f"<p>{escape(' '.join(tip.split()))}</p>"
        return cleaned


# --- Wiki moderation (spec D) ----------------------------------------------------------


class WikiReportForm(forms.Form):
    """Report a problem: one field, because two taps is the whole design."""

    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 4}),
        label="What is wrong?",
        min_length=10,
        max_length=500,
        error_messages={
            "required": "Please say a little more so a lead knows what to look at.",
            "min_length": "Please say a little more so a lead knows what to look at.",
        },
    )

    def clean_reason(self) -> str:
        """Collapse whitespace. The reason is never rendered as markup, only escaped."""
        return " ".join(cast(str, self.cleaned_data["reason"]).split())


class WikiResolveForm(forms.Form):
    """Mark a report reviewed. The note is for the audit trail, not for the reporter."""

    resolution = forms.CharField(
        required=False,
        max_length=300,
        label="What you did (optional)",
        help_text="Recorded for the audit trail. The reporter is not emailed.",
    )


class WikiOfficialNoteForm(forms.Form):
    """The locked staff callout that sits above member content."""

    note = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 5}),
        label="Official note",
        max_length=1000,
        help_text="Members cannot edit or remove this. Keep it to what is true right now.",
        error_messages={"required": "Write the note first, or use Remove Note."},
    )


class WikiArchiveForm(forms.Form):
    """The reason an archived page carries forever, and emails to its author by name.

    Capped at the model's own 300 characters and rejected rather than truncated: a reason
    silently cut in half is read by the author as the whole of what was said to them.
    """

    reason = forms.CharField(
        max_length=300,
        label="Why is this page being removed?",
        error_messages={
            "required": "Add a reason. The author will read it.",
            "max_length": "Keep the reason to one sentence, under 300 characters.",
        },
    )


class WikiDeclineForm(forms.Form):
    """Send a safety proposal back with something its author can act on.

    A textarea rather than the confirm modal's single-line note: this is the one message
    in the round whose entire job is to explain what a member should do next.
    """

    note = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 4}),
        label="What should change?",
        min_length=10,
        max_length=1000,
        help_text="The author gets this by email. Say what would make it publishable.",
        error_messages={
            "required": "Say what should change. The author only has this to go on.",
            "min_length": "Say what should change. The author only has this to go on.",
        },
    )


class WikiRedirectForm(forms.Form):
    """Point an archived page's readers at a live replacement, from the tombstone itself."""

    target = forms.ModelChoiceField(
        queryset=WikiPage.objects.none(),
        required=False,
        label="Point readers at another page",
        empty_label="No replacement page",
        help_text="Only live pages in the same scope.",
    )

    def __init__(self, *args: Any, page: WikiPage, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Same scope only, and never this page or another tombstone. The model re-checks
        # both, so a crafted POST meets the same rule this queryset expresses.
        choices = WikiPage.objects.published().not_archived().exclude(pk=page.pk)
        choices = choices.for_guild(page.guild) if page.guild is not None else choices.space_wide()
        cast(forms.ModelChoiceField, self.fields["target"]).queryset = choices.order_by("title")


class WikiVerifyNoteForm(forms.Form):
    """The optional line a verifier leaves for the next reader.

    One field, so it lives in a modal behind a quiet "with a note…" button. The common
    path is one tap with no form at all — a note must never tax it.
    """

    note = forms.CharField(
        max_length=280,
        required=False,
        label="Note",
        help_text="Anything the next reader should know. Optional.",
        error_messages={"max_length": "Keep the note to 280 characters."},
    )


class WikiWantedPageForm(forms.ModelForm):
    """One row of the Wanted Pages editor.

    A clone from "+ Add A Wanted Page" that nobody typed in is discarded rather than
    blocking Save — Django's ``empty_permitted`` on an extra form does that, and ``extra=0``
    means there is no perpetual blank row in the first place. Both are the FRONTEND.md
    Rule 11 protection; neither needs a hand-rolled ignore path on top.
    """

    class Meta:
        model = WikiWantedPage
        fields = ["title", "note"]
        labels = {"title": "Title", "note": "Note"}
        help_texts = {
            "title": "What should the page be called? Plain words are fine.",
            "note": "Anything the writer should cover.",
        }
        widgets = {"note": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args: Any, guild: Guild | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._scope_guild = guild
        self.fields["note"].required = False

    def clean_title(self) -> str:
        """Trim, enforce a real ask, and refuse a second open row with the same words."""
        title = cast(str, self.cleaned_data["title"]).strip()
        if len(title) < 3:
            raise forms.ValidationError("Give the page a name of at least three characters.")
        normalized = normalize_wiki_ask(title)
        clash = (
            WikiWantedPage.objects.for_guild(self._scope_guild)
            .open()
            .filter(title_normalized=normalized)
            .exclude(pk=self.instance.pk)
        )
        if clash.exists():
            raise forms.ValidationError(f"You already have a request called '{title}'.")
        return title


class BaseWikiWantedPageFormSet(forms.BaseModelFormSet):
    """Catches two rows in one submission asking for the same page.

    The DB's partial unique constraint would raise ``IntegrityError`` here, which reaches
    the member as a 500. Caught up front and rendered through ``non_form_errors``.
    """

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        seen: set[str] = set()
        for form in self.forms:
            if form.cleaned_data.get("DELETE"):
                continue
            title = (form.cleaned_data.get("title") or "").strip()
            if not title:
                continue
            normalized = normalize_wiki_ask(title)
            if normalized in seen:
                raise forms.ValidationError(f"You listed '{title}' twice. Keep one of them.")
            seen.add(normalized)


def build_wiki_wanted_formset(*, data: Any = None, guild: Guild | None) -> Any:
    """The Wanted Pages editor's formset: ``extra=0``, real Delete, scoped validation.

    ``extra=0`` because a perpetual blank row with a required title blocks Save; rows are
    added on demand by the "+ Add A Wanted Page" button cloning ``empty_form``.
    """
    factory = forms.modelformset_factory(
        WikiWantedPage,
        form=WikiWantedPageForm,
        formset=BaseWikiWantedPageFormSet,
        extra=0,
        can_delete=True,
    )
    return factory(
        data,
        queryset=WikiWantedPage.objects.for_guild(guild).open().order_by("-created_at"),
        prefix="wanted",
        form_kwargs={"guild": guild},
    )


class WikiWantedFulfilForm(forms.Form):
    """Mark As Written: one field naming the page that answered the ask.

    Takes an already-materialized **list** of candidate pages, not a queryset: the list is
    fetched once for the whole screen and shared by every row's modal, so a lead looking at
    25 open requests costs one query rather than 25. Both branches resolve by slug, so
    there is one validation path and not two.

    A scope with more than :attr:`CHOICE_LIMIT` pages degrades to a slug text input rather
    than becoming a thousand-option ``<select>`` on a phone.
    """

    CHOICE_LIMIT = 100

    def __init__(self, *args: Any, pages: list[WikiPage], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pages = pages
        if len(pages) > self.CHOICE_LIMIT:
            self.fields["page"] = forms.CharField(
                label="Which page?",
                help_text="The page's web address ending, e.g. sawstop-table-saw.",
                error_messages={"required": "Name the page that answers this."},
            )
        else:
            self.fields["page"] = forms.ChoiceField(
                choices=[("", "Pick a page")] + [(page.slug, page.title) for page in pages],
                label="Which page?",
                help_text="The page that answers this request.",
                error_messages={"required": "Pick the page that answers this."},
            )

    def clean_page(self) -> WikiPage:
        """Resolve the slug to one of the candidate pages, or say why it is not one."""
        slug = cast(str, self.cleaned_data["page"]).strip()
        page = next((candidate for candidate in self._pages if candidate.slug == slug), None)
        if page is None:
            raise forms.ValidationError("That page is not in this guild.")
        return page


class WalkthroughChoiceForm(forms.Form):
    """Take or Exit on a walkthrough button (#1076): which walkthrough, and the choice."""

    class Choice(TextChoices):
        TAKE = "take", "Take the Tour"
        EXIT = "exit", "Exit"

    tour_key = forms.ChoiceField(choices=())
    choice = forms.ChoiceField(choices=Choice.choices)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from core.tours import TOURS

        super().__init__(*args, **kwargs)
        cast(forms.ChoiceField, self.fields["tour_key"]).choices = [(key, key) for key in TOURS]


class PasswordSignInForm(forms.Form):
    """The member edit Permissions tab's Password sign in section (#1659).

    Turning it on needs a temporary password; while it is on, a blank password keeps the current
    one and only the dummy account box changes. Django's password rules are not applied here: the
    admin's password is temporary, and the member's own is checked on Set your password.
    """

    password = forms.CharField(
        required=False,
        strip=False,
        label="Temporary password",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="Tell the member this password. They pick their own the first time they use it.",
    )
    shared_device = forms.BooleanField(
        required=False,
        label="Dummy account (shared iPad)",
        help_text="For a shared iPad like the kiln station: keeps this password and never asks anyone to pick their own.",
    )

    def __init__(self, member: Member, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.member = member
        if member.may_sign_in_with_password:
            self.fields["password"].label = "New temporary password"
            self.fields["password"].help_text = "Leave blank to keep the current password."
        self.fields["shared_device"].initial = member.shared_device

    def clean(self) -> dict[str, Any]:
        """Refuse an account with no login, and turning it on without a password."""
        cleaned: dict[str, Any] = super().clean() or {}
        if self.member.user_id is None:
            raise forms.ValidationError(
                "Add an email in the Emails tab first: this member has no account to sign in to."
            )
        if not self.member.may_sign_in_with_password and not cleaned["password"]:
            self.add_error("password", "Type a temporary password to turn on password sign in.")
        return cleaned


class DiscountReportForm(ReportPeriodForm):
    """The orientation discounts report's period, guild and discount type (#1856), read from the query string.

    ``owners`` are the Guild filter's options, the viewer's own
    (:func:`hub.orientation_discounts.owner_choices`), so a guild they do not run is not a choice.
    """

    guild = forms.ChoiceField(
        required=False,
        label="Guild",
        help_text="A guild with its equipment, or equipment with no guild.",
        error_messages={"invalid_choice": "Pick a guild from the list."},
    )
    kind = forms.ChoiceField(
        required=False,
        label="Discount Type",
        choices=[("", "All types"), *DiscountKind.choices],
        help_text="Why the booking cost less than the regular price.",
        error_messages={"invalid_choice": "Pick a discount type from the list."},
    )

    #: How an owner that is equipment with no guild is written in the Guild filter: "equipment-7".
    EQUIPMENT_PREFIX: ClassVar[str] = "equipment-"

    def __init__(
        self, data: Any, *, months: list[date], owners: list[tuple[str, str]], today: date | None = None
    ) -> None:
        super().__init__(data, months=months, today=today)
        cast(forms.ChoiceField, self.fields["guild"]).choices = [("", "All guilds"), *owners]
        self.offers_guild = len(owners) > 1

    def _chosen(self, name: str) -> tuple[str, str]:
        """The value and label a filter is set to, or two blanks for none or one that is not a choice."""
        value = self.data.get(name, "")
        choices: dict[str, Any] = dict(cast(Any, self.fields[name]).choices)
        return (value, str(choices[value])) if value and value in choices else ("", "")

    @property
    def guild_id(self) -> int | None:
        """The guild the report is narrowed to, once the form is valid."""
        value = self.cleaned_data["guild"]
        return int(value) if value and not value.startswith(self.EQUIPMENT_PREFIX) else None

    @property
    def equipment_id(self) -> int | None:
        """The equipment with no guild the report is narrowed to, once the form is valid."""
        value = self.cleaned_data["guild"]
        return int(value.removeprefix(self.EQUIPMENT_PREFIX)) if value.startswith(self.EQUIPMENT_PREFIX) else None

    @property
    def guild_value(self) -> str:
        """The Guild filter's selected option, or "" for all of them."""
        return self._chosen("guild")[0]

    @property
    def kind_value(self) -> str:
        """The Discount Type filter's selected option, or "" for all of them."""
        return self._chosen("kind")[0]

    @property
    def guild_label(self) -> str:
        """The chosen guild's name, or "" for all of them."""
        return self._chosen("guild")[1]

    @property
    def kind_label(self) -> str:
        """The chosen discount type's name, or "" for all of them."""
        return self._chosen("kind")[1]

    @property
    def carried_filters(self) -> list[tuple[str, str]]:
        """The filters in use, as the pairs every period link and form carries."""
        return [(name, value) for name in ("guild", "kind") if (value := self._chosen(name)[0])]

    @property
    def carried_period(self) -> list[tuple[str, str]]:
        """The period in use, as the pairs every filter form and download link carries."""
        if self.is_range:
            return [(name, self.data.get(name, "")) for name in ("start", "end")]
        return [("month", self.month_value)]
