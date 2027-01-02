"""Models for the Classes app."""

from __future__ import annotations

import hashlib
import itertools
import logging
import re
import secrets
import string
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import date as date_type
from functools import partial
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Self, cast

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import IntegrityError, models, transaction
from django.db.models import (
    Case,
    CheckConstraint,
    Count,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.fields.files import ImageFieldFile
from django.db.models.functions import Cast, Coalesce, Greatest, Now, NullIf
from django.template.defaultfilters import pluralize
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import strip_tags
from django.utils.safestring import SafeString, mark_safe
from django.utils.timezone import localtime
from PIL import UnidentifiedImageError

from classes.pricing import EVENTBRITE_REFUSAL, STANDARD_KEY, STANDARD_NAME, PriceChoice
from core.files import delete_after_commit, delete_orphan_on_replace
from core.html_sanitize import is_editor_html, rich_body_to_text, rich_html_to_text
from core.images import cut_hero_crop, normalize_field_if_uploaded
from core.integrations import eventbrite_choices
from core.integrations.eventbrite_choices import EventbriteCategory, EventbriteSubcategory
from core.models import HERO_CROP_FIELDS, ActivityLine, HeroCropMixin
from core.seo import DESCRIPTION_LIMIT, TITLE_LIMIT
from core.threads import ThreadMessage, ThreadPhoto
from core.validators import validate_image_content, validate_image_size
from core.visit_source import STAMPED_FIELDS as VISIT_SOURCE_FIELDS
from membership.names import user_name_or_email
from membership.space_open import space_note_field, space_open_field

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser, User
    from django.core.files.uploadedfile import UploadedFile

    from billing.credit_spend import RefundSplit
    from billing.models import PaymentRefund
    from core.integrations.eventbrite import ListingCheck, ListingInsight, ListingSchedule
    from core.integrations.google_calendar import GoogleCalendarClient
    from core.models import SiteActivity
    from membership.models import Guild, Member

logger = logging.getLogger(__name__)

# The daily Eventbrite listing check (#1438) stops reading a listing Eventbrite canceled or deleted,
# and a class whose last session ended more than a week ago. Completed and ended are left to the
# session cutoff: a class that gets new dates goes live on Eventbrite again and must be read again.
EVENTBRITE_FINISHED_STATUSES = (
    eventbrite_choices.EventbriteEventStatus.CANCELED,
    eventbrite_choices.EventbriteEventStatus.DELETED,
)
EVENTBRITE_CHECK_AFTER_LAST_SESSION = timedelta(days=7)

DEFAULT_LIABILITY_TEXT = """ASSUMPTION OF RISK AND WAIVER OF LIABILITY

I understand that participation in classes, workshops, and activities at Past Lives Makerspace ("PLM") involves inherent risks, including but not limited to: exposure to tools, machinery, and equipment; risk of cuts, burns, eye injury, hearing damage, and other physical harm; and exposure to dust, fumes, chemicals, and other materials.

I voluntarily assume all risks associated with my participation. I hereby release, waive, and discharge PLM, its owners, officers, employees, instructors, volunteers, and agents from any and all liability, claims, demands, or causes of action arising out of or related to my participation, including negligence.

I agree to follow all safety rules, instructions, and guidelines provided by PLM and its instructors. I understand that failure to do so may result in removal from the class without refund.

I confirm that I am at least 18 years of age (or have a parent/guardian signing on my behalf), that I am physically able to participate, and that I carry my own health insurance or accept financial responsibility for any medical treatment I may require.

Past Lives Makerspace LLC, 2808 SE 9th Ave, Portland, OR 97202"""


DEFAULT_MODEL_RELEASE_TEXT = """MODEL RELEASE AND CONSENT TO USE OF IMAGE

I grant Past Lives Makerspace ("PLM"), its employees, and agents the right to photograph, video record, and otherwise capture my likeness during classes and events, and to use such images for promotional, educational, and marketing purposes including but not limited to: website, social media, printed materials, and press.

I waive any right to inspect or approve the finished images or the use to which they may be applied. I release PLM from any claims arising from the use of my likeness.

I understand that I may revoke this consent at any time by notifying PLM in writing at info@pastlives.space."""

#: Markers that identify seeded demo content. The slug prefix is what every seeder sets
#: and what the catalog gate in ``ClassOfferingQuerySet.public`` filters on; the title
#: prefix is the convention a human follows when building one by hand. See
#: ``ClassOffering.is_demo``.
DEMO_SLUG_PREFIX = "demo-"
DEMO_TITLE_PREFIX = "[DEMO]"

# The Host a Class page, as an admin first sees it. Each constant is the migration
# default of the matching ClassSettings.teach_page_* field, so a fresh database renders
# the whole page with no seed command; an admin edits the words on the classes Settings
# page. No dashes anywhere in this copy: it is member facing.
DEFAULT_TEACH_PAGE_TITLE = "Share What You Love"

DEFAULT_TEACH_PAGE_LEAD = (
    "Run a class for the people already in the shop. Show a technique, teach a skill, "
    "or just get folks making things together. You get a page for it, a sign up list, and the tools "
    "to run the day."
)

DEFAULT_TEACH_PAGE_FEATURES = """\
A Page Worth Sharing: Your class gets its own page with a wide banner photo, a gallery, the schedule, your bio, and a sign up panel that follows the reader down the page.
Your Words, Your Photos: Write it the way you would say it. Add a banner and as many gallery shots as you like, and choose which part of each photo shows.
Sign Ups That Run Themselves: When it fills up, people join a waitlist. The moment a seat opens, the next person is offered it and held for three days.
Everyone On One Screen: See who is coming, mark someone as paid, move a person to another date, and email the whole group without leaving the page.
Paid Or On Sale: Set a price, or put it on sale and the new price shows up everywhere on its own.
Run It Again In One Click: Went well? Make a copy with new dates and keep everything else exactly as it was."""

# The three prose sections are stored as the HTML the rich editor saves (what Quill
# would write), rendered through membership.markdown.render_page_content, which also
# still accepts the older Markdown a no JS textarea might carry.
DEFAULT_TEACH_PAGE_HOW_IT_WORKS = (
    "<ol>"
    "<li><strong>Take the tutorial.</strong> Three short steps, right on this page. The last one has "
    "Become an Instructor, and teaching is on as soon as you press it.</li>"
    "<li><strong>Build your page.</strong> The editor walks you through it in six short steps. "
    "Save a draft any time and come back.</li>"
    "<li><strong>Open sign ups.</strong> Send it for review. Your guild's lead, or an admin when the guild has "
    "no lead, approves it, then it goes into the catalog.</li>"
    "</ol>"
)

DEFAULT_TEACH_PAGE_EXPECTATIONS = (
    "<ul>"
    "<li>Know your material and know the tools you're using.</li>"
    "<li>Show up on time and leave the space the way you found it.</li>"
    "<li>Answer people when they message you through the app.</li>"
    "<li>Tell an admin as early as you can if you need to move or cancel a date.</li>"
    "</ul>"
)

DEFAULT_TEACH_PAGE_FAQ = (
    "<h3>Do I Need to Be an Expert?</h3>"
    "<p>No. You need to be safe and clear. Plenty of great classes are run by people two steps ahead of "
    "everyone else in the room.</p>"
    "<h3>Who Checks My Class?</h3>"
    "<p>Your guild's lead, or an admin when the guild has no lead. Every class is reviewed before it is "
    "published, and one sent back comes with a note saying what to change.</p>"
    "<h3>Can I Charge for It?</h3>"
    "<p>Yes. You set the price when you build the page. Every class costs at least $1.00.</p>"
    "<h3>What If Nobody Signs Up?</h3>"
    "<p>You can cancel from your dashboard and everyone who signed up is told automatically. Nothing is stuck.</p>"
)

DEFAULT_TEACH_PAGE_SPLIT_NOTE = "Every class splits the same way."

DEFAULT_TEACH_PAGE_CTA_TITLE = "Got Something to Share?"

DEFAULT_TEACH_PAGE_CTA_LINE = (
    "Three short steps on how hosting works here. At the end, press Become an Instructor and start your first class."
)

#: Feature card icons, assigned by position (card 1 gets the first key, and so on,
#: wrapping past the end). The order is chosen so the six default cards read right; an
#: admin who reorders the cards moves the icons with the positions, which the field's
#: help text says out loud. Every key has a matching branch in
#: templates/classes/teach/partials/_feature_icon.html.
TEACH_PAGE_FEATURE_ICONS: tuple[str, ...] = (
    "page",
    "image",
    "users",
    "user-check",
    "tag",
    "copy",
    "clipboard",
    "mail",
)


#: The reason a class cancelled by its minimum signups carries (#1182): the cancellation email
#: quotes it to every registrant, and the refunds it starts record it.
MINIMUM_SIGNUPS_CANCEL_REASON = "Not enough people signed up for this class to run."

#: Who the refunders' notice says cancelled a class its minimum cancelled (``instructor_name`` in its copy).
MINIMUM_SIGNUPS_CANCELLED_BY = "The minimum signups rule"

#: How long before registration closes the instructors hear their class is under its minimum.
MINIMUM_SIGNUPS_WARNING_LEAD = timedelta(hours=24)

MAX_GALLERY_IMAGES = 10


class CategoryInUse(Exception):
    """A Class Type delete refused because classes are still filed under it (#1796), with the words to show."""

    def __init__(self, count: int) -> None:
        noun = "class is" if count == 1 else "classes are"
        self.count = count
        self.message = (
            f"{count} {noun} filed under this Class Type, so it cannot be deleted. "
            "Move them to another Class Type first."
        )
        super().__init__(self.message)


class Category(HeroCropMixin, models.Model):
    name = models.CharField(max_length=100, unique=True, help_text="Display name (e.g. Woodworking).")
    slug = models.SlugField(max_length=100, unique=True, help_text="URL slug.")
    sort_order = models.PositiveIntegerField(default=0, help_text="Ascending sort; lower shows first.")
    hero_image = models.ImageField(
        upload_to="classes/categories/",
        blank=True,
        validators=[validate_image_size],
        help_text="Optional header image.",
    )

    def get_hero_image_field_name(self) -> str:
        return "hero_image"

    icon_svg = models.TextField(
        blank=True,
        help_text=(
            "Inline SVG markup shown next to the guild name on public pages. "
            "Tint via currentColor. Defaults to a Lucide icon seeded for known guilds."
        ),
    )
    guild = models.ForeignKey(
        "membership.Guild",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="categories",
        help_text="Optional link to the membership Guild that owns this grouping. Used for Mailchimp tagging.",
    )

    @property
    def logo_prefix(self) -> str | None:
        """SVG logo prefix for this category's color logo in static/img/guild_logos/.

        Resolves from the linked guild's name when that maps to a logo, otherwise
        from the category's own name. Returns None when neither matches a logo file.
        """
        from membership.logos import logo_prefix_for

        if self.guild is not None:
            guild_prefix = self.guild.logo_prefix
            if guild_prefix:
                return guild_prefix
        return logo_prefix_for(self.name)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name = "Class Type"
        verbose_name_plural = "Class Types"

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs) -> None:
        from django.conf import settings

        delete_orphan_on_replace(self, "hero_image")
        normalize_field_if_uploaded(self, "hero_image", settings.IMAGE_MAX_LONG_EDGE_HERO)
        old_guild_id = (
            type(self).objects.filter(pk=self.pk).values_list("guild_id", flat=True).first() if self.pk else None
        )
        super().save(*args, **kwargs)
        update_fields = kwargs.get("update_fields")
        guild_written = update_fields is None or bool({"guild", "guild_id"} & set(update_fields))
        if self.pk and old_guild_id != self.guild_id and guild_written:
            self._repoint_pending_classes()

    @classmethod
    def with_class_count(cls) -> "models.QuerySet[Category]":
        """Class Types with ``class_count``, how many classes are filed under each, in one query (#1796).

        The one count behind both the API's ``classes`` and :meth:`delete_unused`: the runs filed
        under it (``ClassOffering.category``), or, with none, the classes (``ClassRecord.category``),
        since both protect it. A class whose runs all moved or went keeps its record only until they
        do (#1260), so a record here with no run here is rare, but it still blocks a delete and so it
        counts. A class only also listed under it does not.
        """

        def filed(model: type[models.Model]) -> Coalesce:
            rows = model._default_manager.filter(category=OuterRef("pk")).order_by().values("category")
            return Coalesce(Subquery(rows.annotate(n=Count("pk")).values("n")), 0)

        return cls.objects.alias(_runs=filed(ClassOffering), _records=filed(ClassRecord)).annotate(
            class_count=Case(When(_runs__gt=0, then=F("_runs")), default=F("_records"))
        )

    def delete_unused(self) -> None:
        """Delete this Class Type, refused while any class is filed under it: the admin screen's and the API's delete.

        Counted by :meth:`with_class_count`. A class only also listed under it loses that listing.

        Raises:
            CategoryInUse: Classes are filed under it, with how many. Nothing is deleted.
        """
        # The count is an annotation the type checker cannot see through the classmethod.
        in_use: int = getattr(type(self).with_class_count().get(pk=self.pk), "class_count")
        if in_use:
            raise CategoryInUse(in_use)
        self.delete()

    @classmethod
    def with_classes_to_book(cls) -> "models.QuerySet[Category]":
        """Class Types with a class open to book now (#1261): the ones the catalog links and the sitemap lists.

        A Class Type page lists only such classes, so any other Class Type's page is empty. The same
        rule as the catalog's own list (``bookable().listed()``), demo gate included.
        """
        bookable = ClassOffering.objects.bookable().listed()
        # A class also listed under a Class Type (#1375) books there too, a hidden demo type aside.
        also_listed = Q(pk__in=bookable.filter(also_listed_under__isnull=False).values("also_listed_under"))
        hidden_demo = ClassOfferingQuerySet.hidden_demo_category_lookup()
        if hidden_demo:
            also_listed &= ~Q(**hidden_demo)
        return cls.objects.filter(Q(pk__in=bookable.values("category_id")) | also_listed)

    def _repoint_pending_classes(self) -> None:
        """Re-ask the right guild for every class in review here once this Class Type's guild changes (#1183).

        A guild lead's approval publishes, so an open gate must never outlive the guild it asks:
        moving a Class Type to another guild (or off any guild) reruns each pending class's gate
        choice exactly as re-filing one class does (``ClassOffering._repoint_open_guild_lead_gate``).
        """
        for offering in ClassOffering.objects.filter(category=self, status=ClassOffering.Status.PENDING):
            offering.category = self
            offering._repoint_open_guild_lead_gate()


# What the class editors say on the title field when a rename would take another class's name (#1260).
TITLE_TAKEN_MESSAGE = "Another class in this Class Type is already called {title}. Pick a different name."

# Room left under the 255 character slug column for a Class Type and a number after a class's title.
_CLASS_SLUG_BASE_LENGTH = 180
#: A class with no public session in this long, and none to come, is Retired (#1260; Felix, 2026-11-18).
RETIRE_AFTER = timedelta(days=365)

#: How far ahead a listed class's dates go to the Public Google Calendar (#1512): the calendar's own horizon.
GOOGLE_CALENDAR_HORIZON = timedelta(days=180)

#: The longest Search title and Search description an editor may set (#1261): what search results show.
SEARCH_TITLE_LIMIT = TITLE_LIMIT
SEARCH_DESCRIPTION_LIMIT = DESCRIPTION_LIMIT

#: A run's columns whose change can move its class between Scheduled, Between runs and Retired.
_CLASS_STATE_INPUTS = ("status", "is_private", "scheduling_model", "flexible_starts_on", "flexible_ends_on")


class ClassRecord(models.Model):
    """One class across every date it runs (#1260): what keeps one permanent page.

    Each run is a :class:`ClassOffering` with its own dates, seats, price, registrations and
    payouts, and belongs to one class through ``ClassOffering.class_record``. The class holds
    what stays the same from run to run: its address, title and Class Type. Description, photos,
    FAQs and instructors stay on the runs for now; the class page shows its newest run's.
    """

    slug = models.SlugField(
        max_length=255,
        unique=True,
        help_text="The class's permanent address under /classes/. Never changes once set.",
    )
    title = models.CharField(max_length=255, help_text="Public class title, shared by every run.")
    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="class_records",
        help_text="The Class Type every run of this class is filed under.",
    )

    class State(models.TextChoices):
        """Where the class stands for its public page (#1260); :meth:`state_now` is the one rule."""

        SCHEDULED = "scheduled", "Scheduled"
        BETWEEN_RUNS = "between_runs", "Between runs"
        RETIRED = "retired", "Retired"

    state = models.CharField(
        max_length=20,
        choices=State.choices,
        default=State.SCHEDULED,
        help_text="Scheduled, Between runs or Retired. A Retired class's page sends visitors to its Class Type.",
    )
    state_changed_at = models.DateTimeField(
        null=True, blank=True, help_text="When the class last moved between Scheduled, Between runs and Retired."
    )
    no_longer_offered = models.BooleanField(
        default=False,
        help_text="An admin retired this class by hand. Publishing a new run of it clears this.",
    )
    no_longer_offered_at = models.DateTimeField(
        null=True, blank=True, help_text="When an admin marked this class No longer offered."
    )
    no_longer_offered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The admin who marked this class No longer offered.",
    )
    search_title = models.CharField(
        max_length=SEARCH_TITLE_LIMIT,
        blank=True,
        default="",
        help_text="What search results and link previews show as this class's title. Blank uses the generated one.",
    )
    search_description = models.CharField(
        max_length=SEARCH_DESCRIPTION_LIMIT,
        blank=True,
        default="",
        help_text="What search results and link previews show under the title. Blank uses the generated one.",
    )
    # The class's best square photo (Morlock, 2026-12-05): which photo and the square cut from it, used by
    # its Instagram post, its page in the monthly catalog and its flier. The photo itself is never changed.
    square_photo = models.ForeignKey(
        "ClassImage",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The gallery photo the square is cut from. Blank uses the newest run's banner photo.",
    )
    square_crop_x = models.PositiveIntegerField(
        null=True, blank=True, help_text="Left edge of the square, in the photo's own pixels. Blank: no square chosen."
    )
    square_crop_y = models.PositiveIntegerField(
        null=True, blank=True, help_text="Top edge of the square, in the photo's own pixels. Blank: no square chosen."
    )
    square_crop_size = models.PositiveIntegerField(
        null=True, blank=True, help_text="Side of the square, in the photo's own pixels. Blank: no square chosen."
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this class record was created.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When this class record last changed.")

    class Meta:
        ordering = ["title", "pk"]

    def __str__(self) -> str:
        return self.title

    def page_title(self, page_run: "ClassOffering") -> str:
        """The class page's title in search and link previews (#1261): the Search title, else ``page_run``'s generated one."""
        return self.search_title.strip() or page_run.seo_title

    def page_description(self, page_run: "ClassOffering") -> str:
        """The class page's description in search and link previews (#1261): the Search description, else the generated one."""
        return self.search_description.strip() or page_run.seo_description

    def set_search_text(self, **values: str) -> None:
        """Store any of ``search_title`` and ``search_description``, trimmed; one row UPDATE (#1261)."""
        cleaned = {field: value.strip() for field, value in values.items()}
        if not cleaned:
            return
        type(self).objects.filter(pk=self.pk).update(**cleaned, updated_at=timezone.now())
        for field, value in cleaned.items():
            setattr(self, field, value)

    # -- The best square photo (Morlock, 2026-12-05) ----------------------------------------------------

    def square_banner_run(self) -> "ClassOffering | None":
        """The run whose banner photo stands in when no gallery photo is chosen: the newest run with one."""
        return self.runs.exclude(image="").order_by("-pk").first()

    def square_photo_choices(self) -> "list[ClassImage]":
        """Every gallery photo of every run of this class, the order the class page shows them in."""
        return list(
            ClassImage.objects.filter(class_offering__class_record=self).order_by(
                "class_offering_id", "sort_order", "created_at"
            )
        )

    @property
    def square_box(self) -> tuple[int, int, int] | None:
        """The chosen square as (left, top, side) in the photo's own pixels, or None when none is set."""
        if self.square_crop_x is None or self.square_crop_y is None or not self.square_crop_size:
            return None
        return self.square_crop_x, self.square_crop_y, self.square_crop_size

    def set_square_photo(self, image: "ClassImage | None", x: int, y: int, size: int) -> None:
        """Choose the photo (``None`` for the banner) and the square cut from it, then save.

        The square is held to the photo as it displays (its EXIF turn applied), which is how the
        browser showed it to whoever drew the box.

        Raises:
            ValueError: The photo belongs to another class, there is no banner to cut from, or the
                square does not fit inside the photo.
        """
        if image is not None and image.class_offering.class_record_id != self.pk:
            raise ValueError("That photo belongs to another class.")
        source = image.image if image is not None else getattr(self.square_banner_run(), "image", None)
        if not source:
            raise ValueError("This class has no photo to cut a square from.")
        width, height = oriented_size(source)
        if size < 1 or x < 0 or y < 0 or x + size > width or y + size > height:
            raise ValueError(f"The square has to sit inside the photo ({width} × {height}).")
        self.square_photo = image
        self.square_crop_x, self.square_crop_y, self.square_crop_size = x, y, size
        self.save(update_fields=["square_photo", "square_crop_x", "square_crop_y", "square_crop_size", "updated_at"])

    @property
    def public_path(self) -> str:
        """This class's permanent page, ``/classes/<slug>/``."""
        from django.urls import reverse

        return reverse("classes:public_class_detail", kwargs={"slug": self.slug})

    @property
    def is_indexable(self) -> bool:
        """Whether search engines should index this class's page: Scheduled or Between runs (#1260)."""
        return self.state in (self.State.SCHEDULED, self.State.BETWEEN_RUNS) and not self.no_longer_offered

    @classmethod
    def with_date_to_book(cls) -> "models.QuerySet[ClassRecord]":
        """Classes with a run open to book (#1615): the one rule for whether search should see a class page now.

        A run is ``bookable()``: published, not private, not a hidden demo, with its first session
        to come or its flexible window open. Seats are never read, so a full class with a date to
        come stays. The sitemap filters on this, and :attr:`has_date_to_book` asks it about one class,
        so the sitemap and the page's robots tag never disagree.
        """
        return cls.objects.filter(Exists(ClassOffering.objects.bookable().filter(class_record=OuterRef("pk"))))

    @property
    def has_date_to_book(self) -> bool:
        """Whether this class has a run open to book (:meth:`with_date_to_book`); one query."""
        return type(self).with_date_to_book().filter(pk=self.pk).exists()

    def course_json_ld(
        self, page_run: "ClassOffering", dates: "Sequence[ClassOffering]", *, register_links: bool
    ) -> dict[str, Any]:
        """This class as one schema.org Course, with a CourseInstance for each of ``dates`` (#1260).

        ``page_run`` gives the name, description and picture, as the page does. Each date is the
        run's Event data as a CourseInstance, pointing at its own register page unless
        ``register_links`` is off (sign up switched off site wide); ``dates`` carry ``spots_left``
        already counted for the page. A class Between runs has none.
        """
        from urllib.parse import urlsplit

        from django.urls import reverse

        from classes.templatetags.classes_tags import strip_date_suffix
        from core.urls_util import book_absolute_url

        data: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Course",
            "name": self.search_title.strip() or strip_date_suffix(self.title).strip(),
            "description": self.page_description(page_run),
            "url": book_absolute_url(reverse("classes:public_class_detail", kwargs={"slug": self.slug})),
            "provider": {"@type": "Organization", "name": "Past Lives Makerspace"},
        }
        image = page_run.hero_image_url
        if image:
            data["image"] = [image if urlsplit(image).netloc else book_absolute_url(image)]
        lead = dates[0] if dates else page_run  # the soonest open date, else the run the page shows
        data["offers"] = lead._offers_json_ld({"category": "Paid" if lead.price_cents else "Free"})
        instances = []
        for run in dates:
            spots = run.spots_left  # type: ignore[attr-defined]  # counted onto each date by the class page
            event = run.booking_event_json_ld(spots) if register_links else run._event_json_ld(spots)
            if event is not None:
                event.pop("@context")
                instance = {**event, "@type": "CourseInstance", "courseMode": "Onsite"}
                instance["courseSchedule"] = {"@type": "Schedule", "startDate": event["startDate"]}
                if "endDate" in event:
                    instance["courseSchedule"]["endDate"] = event["endDate"]
                minutes = sum(
                    int((session.ends_at - session.starts_at).total_seconds() // 60) for session in run.sessions.all()
                )
                if minutes:
                    hours, rest = divmod(minutes, 60)
                    instance["courseWorkload"] = "PT" + (f"{hours}H" if hours else "") + (f"{rest}M" if rest else "")
                instances.append(instance)
        if instances:
            data["hasCourseInstance"] = instances
        return data

    def state_now(self) -> "ClassRecord.State":
        """The state the rule gives this class at this moment (#1260).

        Retired when an admin marked it No longer offered (Felix, 2026-11-20: allowed even with a date
        to come; publishing a new run clears the mark). Otherwise Scheduled: a published public run
        with a future first session, an open flexible window, or no date set yet. Between runs: none
        of those, but a public session (or a flexible window's last day) in the past 12 months.
        Retired: otherwise.
        """
        if self.no_longer_offered:
            return self.State.RETIRED
        runs = ClassOffering.objects.filter(class_record=self)
        undated = runs.public().filter(scheduling_model=ClassOffering.SchedulingModel.FIXED, sessions__isnull=True)
        if runs.bookable().exists() or undated.exists():
            return self.State.SCHEDULED
        cutoff = timezone.now() - RETIRE_AFTER
        recent = runs.on_class_pages().filter(
            Q(sessions__starts_at__gte=cutoff)
            | Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE, flexible_ends_on__gte=cutoff.date())
        )
        if recent.exists():
            return self.State.BETWEEN_RUNS
        return self.State.RETIRED

    def is_retired_now(self) -> bool:
        """Whether visitors go to the Class Type page instead of this class's own (#1869).

        A stored Retired is checked against :meth:`state_now` before anyone is sent away, so a class
        with a date to book keeps its page even when a write skipped :meth:`refresh_state`. Any other
        stored state costs no query.
        """
        return self.state == self.State.RETIRED and self.state_now() == self.State.RETIRED

    def refresh_state(self, *, actor: "User | None" = None) -> bool:
        """Store :meth:`state_now` and log a move as a CmsActivity row; whether the state moved.

        One row UPDATE, no outside call.
        """
        from classes import activity

        new = self.state_now()
        old = self.state
        if new == old:
            return False
        now = timezone.now()
        type(self).objects.filter(pk=self.pk).update(state=new, state_changed_at=now)
        self.state, self.state_changed_at = new, now
        activity.log(
            CmsActivity.Kind.CLASS_STATE_CHANGED,
            class_offering=ClassOffering.objects.filter(class_record=self).order_by("-pk").first(),
            actor=actor,
            payload={"class": self.slug, "from": old, "to": new},
        )
        return True

    def mark_no_longer_offered(self, by: "User | None") -> None:
        """Retire this class by hand, even with a date still to come (Felix, 2026-11-20)."""
        type(self).objects.filter(pk=self.pk).update(
            no_longer_offered=True, no_longer_offered_at=timezone.now(), no_longer_offered_by=by
        )
        self.no_longer_offered = True
        self.refresh_state(actor=by)

    def offer_again(self, by: "User | None") -> None:
        """Clear the No longer offered mark; the rule then decides the state alone."""
        type(self).objects.filter(pk=self.pk).update(
            no_longer_offered=False, no_longer_offered_at=None, no_longer_offered_by=None
        )
        self.no_longer_offered = False
        self.refresh_state(actor=by)

    def public_runs(self) -> "ClassOfferingQuerySet":
        """This class's runs its page may show: published or archived, not private, not a hidden demo."""
        return ClassOffering.objects.on_class_pages().filter(class_record=self)

    def page_run(self) -> "ClassOffering | None":
        """The run the class page is built from.

        With several dates open for sign up, the newest of them: its description, photos and FAQs
        speak for the class, the soonest date speaks for booking, and each date books from its own
        row. Otherwise the soonest date open for sign up, else the soonest still to come, else the
        newest public run.
        """
        related, prefetched = ("category", "area", "class_record"), ("sessions", "instructor_rows")
        open_runs = list(
            ClassOffering.objects.registration_open()
            .filter(class_record=self)
            .select_related(*related)
            .prefetch_related(*prefetched)
        )
        if len(open_runs) > 1:
            return max(open_runs, key=lambda run: run.pk)
        if open_runs:
            return open_runs[0]
        upcoming = (
            ClassOffering.objects.bookable()
            .filter(class_record=self)
            .select_related(*related)
            .prefetch_related(*prefetched)
            .first()
        )
        if upcoming is not None:
            return upcoming
        return self.public_runs().select_related(*related).prefetch_related(*prefetched).order_by("-pk").first()

    def times_taught(self) -> int:
        """How many public runs of this class have already started: the times it was taught before."""
        return self.public_runs().filter(sessions__starts_at__lt=timezone.now()).distinct().count()

    @classmethod
    def follow_runs(cls, pk: int | None) -> None:
        """Keep class ``pk`` in step with its runs: gone with its last run, and filed where one of them is.

        Called when a run is deleted (one row, a queryset or a cascade, through ``post_delete``).
        A class with no runs left is deleted, so its address is free again and its Class Type can
        go. A class whose Class Type none of its remaining runs is in (one moved by a queryset
        update, which skips ``save``) moves to its newest run's, so it never alone holds a Class
        Type in place.
        """
        record = cls.objects.filter(pk=pk).first()
        if record is None:
            return
        runs = ClassOffering.objects.filter(class_record_id=record.pk)
        newest_category_id = runs.order_by("-pk").values_list("category_id", flat=True).first()
        if newest_category_id is None:
            record.delete()
            return
        if not runs.filter(category_id=record.category_id).exists():
            cls.objects.filter(pk=record.pk).update(category_id=newest_category_id)
        record.refresh_state()  # the run that went may have been the one keeping its state (#1260)

    @classmethod
    def create_for(cls, run: "ClassOffering") -> "ClassRecord":
        """A new class for ``run``, the first of its runs, on a free address made from its title.

        The address is the title part of the run's ``grouping_key`` (its title slugified, any
        imported date dropped), which ``save`` has already worked out.
        """
        base = run.grouping_key.split(":", 1)[0][:_CLASS_SLUG_BASE_LENGTH].strip("-") or "class"
        own_runs = [run.pk] if run.pk else []
        return cls.objects.create(
            slug=cls.free_slug(base, run.category.slug, own_runs),
            title=run.title,
            category_id=run.category_id,
            # No public run yet; its first published date makes it Scheduled, logged as a move.
            state=cls.State.RETIRED,
        )

    @classmethod
    def free_slug(cls, base: str, category_slug: str, own_run_pks: Iterable[int]) -> str:
        """The first of ``base``, ``base-<class type>``, ``base-<class type>-2``... nothing else answers to.

        A class's address must not be another class's, nor the old address of a run in another
        class: that run's links will be sent on to its own class, so the address stays its. A run
        of this class (``own_run_pks``) may already hold it, because that link simply becomes the
        class page.
        """
        own = list(own_run_pks)
        candidates = itertools.chain(
            [base, f"{base}-{category_slug}"],
            (f"{base}-{category_slug}-{n}" for n in itertools.count(2)),
        )
        return next(
            candidate
            for candidate in candidates
            if not cls.objects.filter(slug=candidate).exists()
            and not FoldedClass.objects.filter(slug=candidate).exists()
            and not ClassOffering.objects.filter(slug=candidate).exclude(pk__in=own).exists()
        )


class FoldedClass(models.Model):
    """A class folded into the same class it duplicated (#1617, ``classes.folding``).

    Its old address answers with a 301 to the class it joined, and is never handed to a new class.
    The titles its runs had are kept so the fold can be undone (the migration's reverse).
    """

    slug = models.SlugField(
        max_length=255,
        unique=True,
        help_text="The folded class's old address under /classes/. It now redirects to the class it joined.",
    )
    into = models.ForeignKey(
        ClassRecord,
        on_delete=models.CASCADE,
        related_name="folded_classes",
        help_text="The class it was folded into, which now holds its runs.",
    )
    title = models.CharField(max_length=255, help_text="The folded class's title before the fold.")
    state = models.CharField(
        max_length=20,
        choices=ClassRecord.State.choices,
        help_text="The folded class's state before the fold.",
    )
    runs = models.JSONField(
        default=dict,
        blank=True,
        help_text='Each run moved, by id, with its title and grouping key before the fold: {"<id>": {...}}.',
    )
    folded_at = models.DateTimeField(help_text="When the class was folded.")

    def __str__(self) -> str:
        return f"{self.slug} folded into {self.into_id}"


# Storage folder + ceiling constants for class hero images. Keys under this prefix are
# content-addressed (see core.images.store_content_addressed) so the same picture used by
# many offerings is stored exactly once.
CLASS_IMAGE_PREFIX = "classes/images/"

# Where an Instagram post's picture is stored, content addressed, so classes linking the
# same post (and clones, which carry the key across) share one object.
VIDEO_THUMBNAIL_PREFIX = "classes/video-thumbnails/"

# ``HERO_CROP_FIELDS`` (the four crop columns ``save()`` compares against the stored row) now
# lives in ``core.models`` beside the mixin, shared with the event hero; imported above.


def _flexible_window_open() -> Q:
    """A flexible class whose last day is unset or still to come, on the site's local date.

    The queryset half of :attr:`ClassOffering.flexible_window_ended`: ``bookable()``,
    ``upcoming_published()`` and the lifecycle annotation all read it, so the catalog, the
    Upcoming facet and the Discord digest can never disagree about the day a class leaves.
    Compares the date column to ``localdate()``, never to ``now()``.
    """
    today = timezone.localdate()
    return Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE) & (
        Q(flexible_ends_on__isnull=True) | Q(flexible_ends_on__gte=today)
    )


def _flexible_window_ended() -> Q:
    """A flexible class whose last day is behind us: the day after, it reads Completed."""
    return Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE, flexible_ends_on__lt=timezone.localdate())


class ClassOfferingQuerySet(models.QuerySet["ClassOffering"]):
    def demo(self) -> "ClassOfferingQuerySet":
        """Seeded demo classes: every class whose slug starts with ``demo-`` (#983)."""
        return self.filter(slug__startswith=DEMO_SLUG_PREFIX)

    def public(self) -> "ClassOfferingQuerySet":
        """Published classes visible in the public portal (excludes private).

        Demo classes (a ``demo-`` slug, seeded by the demo_data command) are hidden
        here unless the ``display_demo_classes`` site setting is on, so seeded demo
        content can sit on production without members seeing or booking it. Admin and
        teaching querysets do not route through ``public()`` (they use ``editable_by``
        / ``for_instructor`` / ``hosted_by`` / ``.all()``), so staff always see and
        manage demo classes. ``bookable()`` calls this, so the gate covers the
        catalog, calendar, Discord posts, and every other public class surface at once.
        """
        return self._seen_by_everyone([ClassOffering.Status.PUBLISHED])

    def listed_under(self, **category_lookup: Any) -> "ClassOfferingQuerySet":
        """Runs filed under, or also listed under, the Class Types matching ``category_lookup`` (#1375).

        The one rule every listing surface reads (the catalog's Class Type and guild filters, the
        guild page, its calendar, pulse and signage slide, the featured class picker), so a joint
        class shows wherever either guild lists classes. ``category_lookup`` is a lookup on
        :class:`Category`: ``listed_under(pk=cat.pk)``, ``listed_under(slug=...)``,
        ``listed_under(guild=guild)``. A pk subquery, not a join, so the result never repeats a
        run and stays safe to count, annotate and slice.

        An extra listing under a ``demo-`` Class Type counts only while demo classes show, the
        same gate :meth:`public` keeps. Ownership never reads this: review, editing, payouts and
        billing scope stay on ``category``.
        """
        main = Q(**{f"category__{key}": value for key, value in category_lookup.items()})
        extra_types = Category.objects.filter(**category_lookup).exclude(**self.hidden_demo_category_lookup())
        extra = ClassOffering.objects.filter(also_listed_under__in=extra_types).values("pk")
        return self.filter(main | Q(pk__in=extra))

    @staticmethod
    def hidden_demo_category_lookup() -> dict[str, str]:
        """The Category lookup for ``demo-`` Class Types while demo classes are hidden, else nothing."""
        from core.models import SiteConfiguration

        if SiteConfiguration.load().display_demo_classes:
            return {}
        return {"slug__startswith": DEMO_SLUG_PREFIX}

    def on_class_pages(self) -> "ClassOfferingQuerySet":
        """Runs a class page and its old addresses may show (#1260): :meth:`public`, archived ones too.

        Archiving keeps a run's records; it no longer takes its class's page down.
        """
        return self._seen_by_everyone([ClassOffering.Status.PUBLISHED, ClassOffering.Status.ARCHIVED])

    def _seen_by_everyone(self, statuses: list[str]) -> "ClassOfferingQuerySet":
        """Runs in ``statuses``, not private, and not a demo while demo classes are hidden."""
        from core.models import SiteConfiguration

        qs = self.filter(status__in=statuses, is_private=False)
        if not SiteConfiguration.load().display_demo_classes:
            qs = qs.exclude(slug__startswith=DEMO_SLUG_PREFIX)
        return qs

    def needs_eventbrite_push(self, now: datetime | None = None) -> "ClassOfferingQuerySet":
        """Classes whose Eventbrite push is pending or failed: the retry set.

        A class leaves it once its last session ended more than :data:`EVENTBRITE_CHECK_AFTER_LAST_SESSION`
        ago, the same cut-off as the daily check. Without that, a push that never succeeds is retried every
        hour for good: class 604 failed on Nov 3, class 675 sat pending from Oct 8, and both were still being
        pushed on Dec 11, weeks after they ran. A class with no session yet stays in, and one that gets new
        dates comes back. code-testing bugs/2026-12-11-a-retry-set-with-no-way-out.md.
        """
        return self.filter(
            eventbrite_sync_state__in=[
                ClassOffering.EventbriteSyncState.PENDING,
                ClassOffering.EventbriteSyncState.FAILED,
            ]
        ).not_long_over(now)

    def not_long_over(self, now: datetime | None = None) -> "ClassOfferingQuerySet":
        """Classes with no session yet, or whose last session ended within :data:`EVENTBRITE_CHECK_AFTER_LAST_SESSION`."""
        cutoff = (now or timezone.now()) - EVENTBRITE_CHECK_AFTER_LAST_SESSION
        return self.annotate(eventbrite_last_session_ends_at=Max("sessions__ends_at")).filter(
            Q(eventbrite_last_session_ends_at__isnull=True) | Q(eventbrite_last_session_ends_at__gte=cutoff)
        )

    def eventbrite_listings_to_check(self, now: datetime | None = None) -> "ClassOfferingQuerySet":
        """Classes with an event on Eventbrite still worth reading: what the daily check covers (#1438).

        Leaves out a listing plfog ended, one Eventbrite last read as canceled or deleted
        (:data:`EVENTBRITE_FINISHED_STATUSES`), and a class whose last session
        ended more than :data:`EVENTBRITE_CHECK_AFTER_LAST_SESSION` ago. A class with no session yet stays in.
        """
        return (
            self.exclude(eventbrite_event_id="")
            .exclude(eventbrite_sync_state=ClassOffering.EventbriteSyncState.ENDED)
            .exclude(eventbrite_status__in=EVENTBRITE_FINISHED_STATUSES)
            .not_long_over(now)
        )

    def mark_eventbrite_gallery_changed(self) -> int:
        """Send the listed classes here back to the retry set because their gallery changed; returns how many.

        One UPDATE and no Eventbrite call, so a gallery upload, reorder or delete stays instant;
        ``retry_eventbrite_pushes`` re-syncs them on its next tick. Only ``LISTED`` rows move:
        a pending or failed class is already in the retry set, and an unlisted one has no page.
        """
        from core.integrations.eventbrite import EventbriteSync

        return self.filter(eventbrite_sync_state=ClassOffering.EventbriteSyncState.LISTED).update(
            eventbrite_sync_state=ClassOffering.EventbriteSyncState.PENDING,
            eventbrite_sync_error=EventbriteSync.GALLERY_CHANGED,
        )

    def mark_eventbrite_edit_saved(self) -> int:
        """Send the listed classes here back to the retry set because their details changed; returns how many.

        The queryset form of ``ClassOffering.mark_eventbrite_edit_saved`` for the one bulk edit
        there is, a class's new title reaching its other runs (#1260): one UPDATE and no Eventbrite
        call, and ``retry_eventbrite_pushes`` sends each on its next tick. Only ``LISTED`` rows
        move, as for a gallery change.
        """
        from core.integrations.eventbrite import EventbriteSync

        # As the instance method: nothing is queued for a class nobody agreed the rules for (#725),
        # which ``sync_listing`` would leave pending for ever.
        return (
            self.filter(eventbrite_sync_state=ClassOffering.EventbriteSyncState.LISTED)
            .exclude(eventbrite_rules_agreed_at__isnull=True)
            .update(
                eventbrite_sync_state=ClassOffering.EventbriteSyncState.PENDING,
                eventbrite_sync_error=EventbriteSync.EDIT_SAVED,
            )
        )

    def refile_into_guild_categories(self, assignments: dict[int, int]) -> tuple[int, list[str]]:
        """Re-file offerings into guild-linked categories; returns how many changed and what was skipped.

        ``assignments`` maps offering pk → target Category pk. Only offerings
        currently in a guild-less category and only guild-linked targets apply;
        a stale or invalid pair is skipped silently (another admin may have
        re-filed that row mid-edit). Both sides load in one query each, but rows
        save one-by-one on purpose: ``ClassOffering.save`` recomputes
        ``grouping_key`` when the category changes, which ``bulk_update`` would
        skip and quietly break catalog card grouping.

        A row whose Class Type already has a class by its name is refused (#1260). Each row saves
        in its own atomic block, so a refusal skips that class, all of its runs, and the rest of
        the batch still applies. The second value is one line per skipped class for the page.
        """
        targets = Category.objects.filter(guild__isnull=False).in_bulk(assignments.values())
        offerings = self.filter(category__guild__isnull=True).in_bulk(assignments.keys())
        applied = 0
        skipped: list[str] = []
        skipped_classes: set[int | None] = set()
        for offering_pk, target_pk in assignments.items():
            offering = offerings.get(offering_pk)
            target = targets.get(target_pk)
            if offering is None or target is None or offering.class_record_id in skipped_classes:
                continue
            offering.category = target
            try:
                with transaction.atomic():
                    offering.save(update_fields=["category"])
            except ValidationError:
                skipped_classes.add(offering.class_record_id)
                skipped.append(f"{offering.title}: {target.name} already has a class with this name")
                continue
            applied += 1
        return applied, skipped

    def for_legacy_alias(self, alias: str) -> "ClassOffering | None":
        """The imported offering whose old classes.pastlives.space page was ``/class/<alias>``.

        The import set each imported offering's slug to its Drupal path alias, with ``-legacy``
        appended when the alias was already taken. ``None`` when nothing here came from that
        page, or its slug has been changed since.
        """
        return self.exclude(legacy_cms_id="").filter(slug__in=[alias, f"{alias}-legacy"]).order_by("pk").first()

    def bookable(self) -> "ClassOfferingQuerySet":
        """Public classes still open for sign-up, soonest first.

        Published and non-private, and either flexibly scheduled with its window still
        open or with a *first* session still in the future. A dated class — single or
        series — drops out the instant its first session begins: you can't join a series
        part-way through, so a started series is never bookable. A flexible class stays
        while it has no last day or its last day is today or later on the site's local
        date (:func:`_flexible_window_open`); whatever session rows it still carries are
        never read. Flexible / undated classes sort last. (Seat availability is separate —
        see ``spots_remaining``.)
        """
        from django.db.models import Min

        now = timezone.now()
        return (
            self.public()
            .annotate(first_session_at=Min("sessions__starts_at"))
            .filter(
                _flexible_window_open()
                | Q(scheduling_model=ClassOffering.SchedulingModel.FIXED, first_session_at__gte=now)
            )
            .order_by(F("first_session_at").asc(nulls_last=True), "title")
            .distinct()
        )

    def registration_open(self) -> "ClassOfferingQuerySet":
        """The :meth:`bookable` classes a visitor can still register for right now.

        Narrower than ``bookable()`` by the registration cutoff: a dated class whose
        ``registration_cutoff_hours`` is set drops out once its first session is that close
        (at the cutoff instant it is already closed). A class with the cutoff off and a
        flexible class pass straight through. The catalog keeps reading ``bookable()``, so a
        closed class is still listed; this scopes the surfaces that take a sign-up.
        """
        # The Cast is for SQLite: its duration arithmetic allows IntegerField operands and
        # refuses PositiveIntegerField by name. PostgreSQL multiplies the interval natively.
        hours = Cast("registration_cutoff_hours", IntegerField())
        cutoff = ExpressionWrapper(hours * Value(timedelta(hours=1)), output_field=DurationField())
        return self.bookable().filter(
            Q(registration_cutoff_hours__isnull=True)
            | Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
            | Q(first_session_at__gt=Now() + cutoff)
        )

    def giftable(self) -> "ClassOfferingQuerySet":
        """The :meth:`registration_open` classes with a seat left: what Gift a Class may seat someone in (#1703).

        A flexible class has no seat cap, so it always has room. The seat count is the
        ``CAPACITY_CONSUMING_REGISTRATION_STATUSES`` one ``spots_remaining`` reads, plus the
        waitlisted people still inside their time to claim a freed seat
        (:meth:`ClassOffering.outstanding_waitlist_claims`, the count Restore holds back for), so a
        gift never takes a seat just offered to someone waiting. A gift of a class with price options
        is its first option, so the class needs that many places left (#1842).
        """
        used = Registration.objects.filter(status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES).places_per_class()
        claims = Registration.objects.filter(
            status=RegistrationStatus.WAITLISTED, waitlist_notified_at__gte=ClassSettings.claim_window_start()
        ).places_per_class()
        options = ClassPriceOption.objects.filter(class_offering=OuterRef("pk"), removed_at__isnull=True)
        return (
            self.registration_open()
            .annotate(
                gift_seats_used=used,
                gift_seats_claimed=claims,
                gift_seats_needed=Case(When(Exists(options), then=F("people_per_signup")), default=Value(1)),
            )
            .filter(
                Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
                | Q(capacity__gte=F("gift_seats_used") + F("gift_seats_claimed") + F("gift_seats_needed"))
            )
        )

    def with_minimum_signups(self) -> "ClassOfferingQuerySet":
        """Live dated classes with a minimum and a cutoff, annotated for the minimum's two decisions (#1182).

        Adds ``first_session_at`` (the earliest session ever, the ``bookable()`` contract),
        ``minimum_decided_at`` (that start less the cutoff, the twin of
        :attr:`ClassOffering.registration_closes_at`) and ``confirmed_signups`` (a subquery, so
        the session join never multiplies it). A class whose confirmed signups already reach its
        minimum is still listed; :meth:`under_minimum` narrows to the ones short of it. A class with
        price options counts the people its confirmed signups cover (``Registration.places``, #1842).
        """
        from django.db.models import DateTimeField, Min

        hours = Cast("registration_cutoff_hours", IntegerField())
        cutoff = ExpressionWrapper(hours * Value(timedelta(hours=1)), output_field=DurationField())
        return self.filter(
            status=ClassOffering.Status.PUBLISHED,
            scheduling_model=ClassOffering.SchedulingModel.FIXED,
            minimum_signups__isnull=False,
            registration_cutoff_hours__isnull=False,
        ).annotate(
            first_session_at=Min("sessions__starts_at"),
            minimum_decided_at=ExpressionWrapper(F("first_session_at") - cutoff, output_field=DateTimeField()),
            confirmed_signups=Registration.objects.filter(status=RegistrationStatus.CONFIRMED).places_per_class(),
        )

    def under_minimum(self) -> "ClassOfferingQuerySet":
        """:meth:`with_minimum_signups` narrowed to the classes with fewer confirmed signups than their minimum."""
        return self.with_minimum_signups().filter(confirmed_signups__lt=F("minimum_signups"))  # type: ignore[misc]  # django-stubs can't see annotate() aliases

    def due_minimum_cancel(self, now: datetime) -> "ClassOfferingQuerySet":
        """The classes the minimum cancels at ``now``: registration closed, not started, still short (#1182).

        A catch-up sweep, not a tick window: a class whose cutoff passed while the job was down
        is still caught on the next run, until its first session starts. Only a class that was
        live before its registration closed: one published after its close never took signups
        against the minimum, so it is never cancelled by it. A legacy class with no publish
        stamp counts as published long ago.
        """
        published_before_close = Q(published_at__isnull=True) | Q(published_at__lt=F("minimum_decided_at"))
        return self.under_minimum().filter(
            published_before_close, minimum_decided_at__lte=now, first_session_at__gt=now
        )  # type: ignore[misc]  # django-stubs can't see annotate() aliases

    def upcoming(self) -> "ClassOfferingQuerySet":
        """Classes that haven't started yet — any status, any visibility.

        Keeps flexibly scheduled classes, dated classes whose *first* session is
        still in the future, and classes with no sessions on the calendar yet
        (drafts under review are usually undated — staff pickers must still
        offer them). Only a class already underway or finished drops out. Unlike
        ``bookable`` this applies no status/visibility gate: it scopes *staff*
        pickers (e.g. the move-student form), where drafts and private classes
        are fair game.
        """
        from django.db.models import Min

        now = timezone.now()
        return (
            self.annotate(first_session_at=Min("sessions__starts_at"))
            .filter(
                Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
                | Q(first_session_at__gte=now)
                | Q(first_session_at__isnull=True)
            )
            .distinct()
        )

    def discount_code_targets(self, *, keep_pk: int | None = None) -> "ClassOfferingQuerySet":
        """The classes the Re-assign modal offers a discount code (#764): upcoming, never cancelled
        or archived, by title.

        ``keep_pk`` is the code's current class, kept in the list even once it has started, so the
        modal opens on what the code is scoped to today instead of a blank pick.
        """
        upcoming = self.upcoming().exclude(status__in=[ClassOffering.Status.CANCELLED, ClassOffering.Status.ARCHIVED])
        chosen = Q(pk__in=upcoming.values("pk"))
        if keep_pk is not None:
            chosen |= Q(pk=keep_pk)
        return self.filter(chosen).prefetch_related("sessions").order_by("title")

    def teaching_members(self, *, keep_pk: int | None = None) -> "models.QuerySet[Member]":
        """The members who teach at least one of these classes, by name: the Re-assign modal's
        instructor picker (#764).

        Every listed instructor counts, not only the payee (#686), but only an active member who
        still holds instructor access (#818): former members and "Deleted Member" rows left by
        account deletion never show. ``keep_pk`` is the code's current instructor, kept even once
        they no longer qualify, so the modal opens on what the code is scoped to today instead of
        a blank pick.
        """
        from membership.models import Member

        chosen = Q(
            pk__in=ClassInstructor.objects.filter(class_offering__in=self).values("member_id"),
            status=Member.Status.ACTIVE,
        ) & ~Q(instructor_slug="")
        if keep_pk is not None:
            chosen |= Q(pk=keep_pk)
        by_name = Coalesce(NullIf("preferred_name", Value("")), "full_legal_name")
        return Member.objects.filter(chosen).order_by(by_name, "pk")

    def pending_review(self) -> "ClassOfferingQuerySet":
        return self.filter(status="pending")

    # --- Derived lifecycle (one property, one badge) -------------------------

    def with_lifecycle_inputs(self) -> "ClassOfferingQuerySet":
        """Annotate the three inputs :attr:`ClassOffering.lifecycle` needs, so lists resolve
        every row's badge with no per-row queries.

        ``last_session_at`` (the latest session end), ``open_guild_gate`` (an undecided
        GUILD_LEAD row exists) and ``bounced`` (a CHANGES_REQUESTED / DENIED row exists)
        are the only facts the property reads beyond the row itself; ``lifecycle_order``
        is the same resolution folded into one integer so a list can sort on it. Calling
        this twice is safe: an already-annotated queryset is returned unchanged.
        """
        if "lifecycle_order" in self.query.annotations:
            return self
        now = timezone.now()
        open_guild = ClassApproval.objects.filter(
            class_offering=OuterRef("pk"), role=ClassApproval.Role.GUILD_LEAD, decision=""
        )
        bounced = ClassApproval.objects.filter(class_offering=OuterRef("pk"), decision__in=_BOUNCE_DECISIONS)
        return self.annotate(
            last_session_at=Max("sessions__ends_at"),
            open_guild_gate=Exists(open_guild),
            bounced=Exists(bounced),
        ).annotate(
            lifecycle_order=Case(
                When(status=ClassOffering.Status.DRAFT, bounced=True, then=Value(1)),
                When(status=ClassOffering.Status.DRAFT, then=Value(0)),
                When(status=ClassOffering.Status.PENDING, open_guild_gate=True, then=Value(2)),
                When(status=ClassOffering.Status.PENDING, then=Value(3)),
                When(
                    status=ClassOffering.Status.PUBLISHED,
                    scheduling_model=ClassOffering.SchedulingModel.FIXED,
                    last_session_at__lt=now,
                    then=Value(5),
                ),
                # A flexible class reads its own last day off the row; no extra annotation needed.
                When(_flexible_window_ended(), status=ClassOffering.Status.PUBLISHED, then=Value(5)),
                When(status=ClassOffering.Status.PUBLISHED, then=Value(4)),
                When(status=ClassOffering.Status.CANCELLED, then=Value(6)),
                default=Value(7),
                output_field=IntegerField(),
            )
        )

    def with_readiness_inputs(self) -> "ClassOfferingQuerySet":
        """Annotate the two relation facts :meth:`ClassOffering.readiness` reads, so a list can
        gate every draft's quick Submit button with no per-row queries.

        ``has_gallery_photo`` (a gallery row exists) and ``has_future_session`` (a session
        starting from now on exists) are the only facts readiness needs beyond the row itself.
        Annotations are a snapshot: read them off a row whose sessions you then change and
        they are stale, so this belongs on read-only lists, never on the composer's own
        lookup. Calling this twice is safe: an already annotated queryset comes back as an
        unchanged clone.
        """
        if "has_future_session" in self.query.annotations:
            return self.all()
        return self.annotate(
            has_gallery_photo=Exists(ClassImage.objects.filter(class_offering=OuterRef("pk"))),
            has_future_session=Exists(
                ClassSession.objects.filter(class_offering=OuterRef("pk"), starts_at__gte=timezone.now())
            ),
        )

    def awaiting_admin(self) -> "ClassOfferingQuerySet":
        """PENDING classes with no open guild-lead gate: the admin's own queue.

        A PENDING class with zero approval rows still lands here, so nothing waits on
        nobody.
        """
        return self.with_lifecycle_inputs().filter(status=ClassOffering.Status.PENDING, open_guild_gate=False)  # type: ignore[misc]  # django-stubs can't see annotate() aliases

    def awaiting_guild_lead_any(self) -> "ClassOfferingQuerySet":
        """PENDING classes whose guild-lead gate is still open, for any guild."""
        return self.with_lifecycle_inputs().filter(status=ClassOffering.Status.PENDING, open_guild_gate=True)  # type: ignore[misc]  # django-stubs can't see annotate() aliases

    def changes_requested(self) -> "ClassOfferingQuerySet":
        """Drafts a reviewer bounced (changes requested or declined) and nobody resubmitted."""
        return self.with_lifecycle_inputs().filter(status=ClassOffering.Status.DRAFT, bounced=True)  # type: ignore[misc]  # django-stubs can't see annotate() aliases

    def upcoming_published(self) -> "ClassOfferingQuerySet":
        """Published classes that have not finished: flexible with an open window, undated, or with a session still to come."""
        now = timezone.now()
        fixed = Q(scheduling_model=ClassOffering.SchedulingModel.FIXED)
        return (
            self.with_lifecycle_inputs()
            .filter(status=ClassOffering.Status.PUBLISHED)
            .filter(
                _flexible_window_open()
                | (fixed & Q(last_session_at__isnull=True))
                | (fixed & Q(last_session_at__gte=now))
            )
        )

    def listed(self) -> "ClassOfferingQuerySet":
        """Runs public listings may show: not of a class marked No longer offered (#1260).

        Such a class is no longer offered, but people already signed up for one of its dates keep
        their seat and the date still takes place, so only where the public browses leaves it out:
        the catalog and Class Type pages, the sitemap and new Discord class posts. Calendars,
        registration and everything else still see the run.
        """
        return self.exclude(class_record__no_longer_offered=True)

    def completed(self) -> "ClassOfferingQuerySet":
        """Published classes that have ended: a dated class's last session, or a flexible class's last day."""
        now = timezone.now()
        return (
            self.with_lifecycle_inputs()
            .filter(status=ClassOffering.Status.PUBLISHED)
            .filter(
                Q(scheduling_model=ClassOffering.SchedulingModel.FIXED, last_session_at__lt=now)
                | _flexible_window_ended()
            )
        )

    def still_running(self) -> "ClassOfferingQuerySet":
        """Published classes that have not ended: the ones a QR or flyer can still sell (#1452)."""
        return self.filter(status=ClassOffering.Status.PUBLISHED).exclude(pk__in=self.completed().values("pk"))

    def cancelled(self) -> "ClassOfferingQuerySet":
        return self.filter(status=ClassOffering.Status.CANCELLED)

    def awaiting_guild_lead(self, member: "Member") -> "ClassOfferingQuerySet":
        """Pending classes whose undecided guild-lead gate this member reviews (#816).

        A class qualifies when it is PENDING, its category's guild is one this member
        leads or is a Class Reviewer of (:attr:`Member.class_reviewed_guilds`; plain staff
        are not), and it has an undecided ``GUILD_LEAD`` approval row. A class the member
        teaches is listed too, the same audience :meth:`Guild.class_reviewers` asks (#883).
        A PENDING class with no guild and an undecided ``ADMIN`` row is listed for anyone who
        could take it into a guild (:meth:`ClassOffering.guilds_reviewed_by`, #1804).
        """
        guilded = Q(
            category__guild__in=member.class_reviewed_guilds,
            approvals__role="guild_lead",
            approvals__decision="",
        )
        # A class with no guild waits on every guild's reviewers until one takes it (#1804).
        guildless = Q(
            Exists(ClassOffering.guilds_reviewed_by(member)),
            category__guild__isnull=True,
            approvals__role="admin",
            approvals__decision="",
        )
        return self.filter(guilded | guildless, status="pending").distinct()

    def for_instructor(self, instructor: "Member") -> "ClassOfferingQuerySet":
        """Classes this member is listed as an instructor of (#686).

        The join is on the instructors rows filtered to one member, and a member is on a
        class at most once (``ClassInstructor``'s unique constraint), so it yields one row
        per class and needs no ``.distinct()``; callers keep chaining annotations on it.
        """
        return self.filter(instructors=instructor)

    def hosted_by(self, member: "Member") -> "ClassOfferingQuerySet":
        """Classes this member teaches or authored (an instructors row OR created_by).

        ``.distinct()`` is load-bearing since #686: the OR makes the instructors join a
        left join over every row of the class, so a class this member authored and that
        two people teach came back twice without it. ``member`` must be a real Member:
        callers guard ``None`` (passing ``None`` would match every class with a NULL
        author, the opposite of intended).
        """
        return self.filter(Q(instructors=member) | Q(created_by=member)).distinct()

    def editable_by(self, member: "Member") -> "ClassOfferingQuerySet":
        """Offerings this member may edit.

        Admins may edit any class. Everyone else may edit the classes they instruct
        plus any class whose category belongs to a guild they lead or hold a staff
        role on.
        """
        if member.is_fog_admin:
            return self
        return self.filter(
            Q(instructors=member)
            | Q(category__guild__guild_lead=member)
            | Q(category__guild__staff_memberships__member=member)
        ).distinct()

    def spots_remaining_map(self) -> dict[int, int | None]:
        """Map of ``{offering_pk: spots_remaining}`` for this queryset in one query.

        Mirrors the ``ClassOffering.spots_remaining`` property but batched, so the
        catalog can show per-date seat counts without an N+1 of count queries. A flexible
        class maps to ``None``, as the property answers: no seat cap, never full.
        """
        taken = Registration.objects.filter(status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES).places_per_class()
        rows = self.annotate(used=taken).values("pk", "capacity", "used", "scheduling_model")
        return {
            row["pk"]: (
                None
                if row["scheduling_model"] == ClassOffering.SchedulingModel.FLEXIBLE
                else max(0, row["capacity"] - row["used"])
            )
            for row in rows
        }


_SLUG_RETRY_LIMIT = 5


def _unique_slug(base: str, exclude_pk: int | None) -> str:
    """A slug derived from ``base`` that no other ClassOffering currently holds.

    Returns ``base`` when it is free, otherwise ``base-2``, ``base-3``, … Pass the
    offering's own ``pk`` as ``exclude_pk`` so re-checking a row against itself never
    reads as a collision; ``None`` (a not-yet-saved offering) excludes nothing. This is
    a check-then-set probe that closes the common case but not a genuine race — the save
    paths pair it with :func:`_save_with_unique_slug` to retry on the unique constraint.
    """
    candidate = base
    n = 1
    while True:
        taken = ClassOffering.objects.filter(slug=candidate)
        if exclude_pk is not None:
            taken = taken.exclude(pk=exclude_pk)
        if not taken.exists():
            return candidate
        n += 1
        candidate = f"{base}-{n}"


def _is_slug_unique_violation(error: IntegrityError) -> bool:
    """True when ``error`` is the ClassOffering ``slug`` unique constraint failing.

    Portable across SQLite ("UNIQUE constraint failed: classes_classoffering.slug") and
    PostgreSQL ("duplicate key value ... Key (slug)=…") — both name the ``slug`` column.
    A non-slug integrity error is left to propagate rather than pointlessly retried.
    """
    return "slug" in str(error).lower()


def _save_with_unique_slug(
    offering: "ClassOffering",
    base: str,
    *,
    exclude_pk: int | None,
    save: Callable[[], None],
) -> None:
    """Stamp ``offering`` with a unique slug from ``base`` and persist, retrying on a race.

    Probes with :func:`_unique_slug`, then runs ``save`` inside ``transaction.atomic()`` so
    a losing write never poisons the outer connection. If a concurrent writer claimed the
    same slug between the probe and the save, the unique constraint raises ``IntegrityError``;
    we re-derive the next free suffix (the winning row is now visible) and retry, bounded at
    ``_SLUG_RETRY_LIMIT`` attempts before re-raising. A non-slug integrity error propagates
    immediately.
    """
    for attempt in range(_SLUG_RETRY_LIMIT):
        offering.slug = _unique_slug(base, exclude_pk)
        class_record_id = offering.class_record_id
        try:
            with transaction.atomic():
                save()
            return
        except IntegrityError as error:
            # A class the failed save started for the run rolled back with it (#1260); the retry
            # must not point at it.
            offering.class_record_id = class_record_id
            if not _is_slug_unique_violation(error) or attempt == _SLUG_RETRY_LIMIT - 1:
                raise


# Keyword → guild-category-name rules for the bulk guild-tagging suggester. Ordered
# most→least specific so a compound term wins for the guild that actually owns it
# (e.g. "Stained Glass" hits Glass before Woodworking's "\bstained" would ever apply).
# The first entry whose pattern matches the title+description AND whose named category
# exists wins; see ``ClassOffering.suggest_guild_category``.
GUILD_CATEGORY_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("Art Framing", r"\bfram(?:e|ing)\b|\bshadowbox\b|\bmat\s*cut"),
    ("Glass", r"\bglass|lampwork|borosilicate|\bboro\b|\bfrit\b|\bfus(?:ed|ing)\b|\bstained\b"),
    (
        "Ceramics",
        r"ceramic|\bclay\b|potter|wheel[- ]throw|\bglaz(?:e|ing)|\bteapot\b|hand[- ]?build|\bkiln\b|porcelain",
    ),
    ("Metalworking", r"blacksmith|\bforg(?:e|ing|ed)\b|\bweld|\bknife|\bmetal\b|\banvil\b|\bplasma\b|\bsteel\b"),
    ("Leatherworking", r"leather"),
    ("Textiles", r"\bsew|\bknit|crochet|\bquilt|\bweav|\bdye|\bfiber\b|embroider|\bfelt\b|macram|textile|\byarn\b"),
    ("Jewelry", r"jewel|lapidary|silversmith|\bearring|\bring[- ]making"),
    ("Technology", r"\blaser\b|3[dD][- ]print|\bcnc\b|arduino|electronic|microcontroller|\brobot"),
    ("Woodworking", r"\bwood|\blathe\b|\bcarv|joinery|\bspoon\b|sawstop"),
    ("Gardeners", r"\bgarden|\bcompost|\bseed[- ]start|\bplant\b"),
    ("Food Independence", r"\bferment|\bcanning\b|sourdough|\bcheese|\bpickl|\bpreserv(?:e|ing)\b|\bcook"),
    ("Visual Arts", r"\bpaint|\bdraw|printmak|screen[- ]?print|collage|\bsketch|\bacrylic|watercolor"),
    ("Writers", r"\bwrit(?:e|ing|er)|poetry|\bzine\b"),
)

# Patterns compiled once at import; paired 1:1 with GUILD_CATEGORY_KEYWORDS by order.
_COMPILED_GUILD_CATEGORY_KEYWORDS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE)) for name, pattern in GUILD_CATEGORY_KEYWORDS
)


DEFAULT_SALE_BANNER_TEXT = "🔥 Limited-time sale — save on this class while it lasts!"

# Reviewer decisions that send a class back to DRAFT. A draft carrying one of these
# rows reads "Changes requested" everywhere instead of masquerading as a fresh draft.
_BOUNCE_DECISIONS: tuple[str, ...] = ("changes_requested", "denied")

#: The note on a gate nobody decided: closed as approved when another reviewer's approval
#: published the class (``ClassOffering.on_review_decision_recorded``). The pipeline reads it
#: to credit the reviewer who actually decided.
AUTO_CLOSED_NOTE_PREFIX = "Approved automatically when "

# The shortest description that counts as "a real description" for readiness. Every string that
# names the number to a member (the checklist hint, the field's help text, the composer's live
# count) is built from this constant, so none of them can drift from the rule.
READINESS_MIN_DESCRIPTION_CHARS = 40
READINESS_DESCRIPTION_HINT = f"Write at least {READINESS_MIN_DESCRIPTION_CHARS} characters about the class."


def oriented_size(photo: ImageFieldFile) -> tuple[int, int]:
    """(width, height) of a stored photo as it displays: its EXIF turn applied, as a browser shows it.

    Raises:
        ValueError: The file cannot be read as an image.
    """
    from PIL import Image, ImageOps

    try:
        with photo.open("rb") as handle, Image.open(handle) as image:
            shown = ImageOps.exif_transpose(image)
            return shown.width, shown.height
    except (OSError, UnidentifiedImageError) as error:
        raise ValueError("The photo could not be read.") from error


def description_length(text: str) -> int:
    """How many characters a description counts for: what a member reads on the class page.

    Editor HTML (a block tag is what marks it) counts its text alone: the tags are the editor's,
    not the member's, and a ``<`` the instructor typed reached us as ``&lt;`` and is unescaped back
    before counting. Plain text counts as typed, brackets and all, because the page renders it
    escaped and a typed ``<safety glasses>`` is on screen in full (issue #425: ``strip_tags`` used
    to read it as markup and refuse a description that was long enough). Either way whitespace
    runs collapse to one space and the ends are trimmed, because the page shows a run of blank
    lines as one break and a browser shows a run of spaces as one.
    ``static/js/composer_description_count.js`` mirrors this rule for the live count, reading the
    editor's own text, and ``classes/spec/models/class_readiness_spec.py`` pins that the two carry
    the same expression.
    """
    if is_editor_html(text):
        text = rich_html_to_text(text)
    return len(" ".join(text.split()))


@dataclass(frozen=True)
class ReadinessItem:
    """One line of the submit checklist: what a class needs before it can go to a reviewer.

    ``anchor`` is the DOM id of the field on the edit page the hint links to.
    """

    ok: bool
    label: str
    hint: str
    anchor: str


def flexible_window_has_ended(ends_on: date_type | None) -> bool:
    """True once a flexible class's last day is behind the site's local date.

    The one rule behind :attr:`ClassOffering.flexible_window_ended` and the admin create
    preflight, which reads the validated form before any row exists. A class whose last day
    is today still runs; it leaves the catalog tomorrow.
    """
    return ends_on is not None and ends_on < timezone.localdate()


def readiness_items(
    *,
    has_hero: bool,
    has_gallery: bool,
    description: str,
    scheduling_model: str,
    flexible_window_ended: bool,
    has_future_session: bool,
    capacity: int,
) -> list[ReadinessItem]:
    """The five readiness checks as pure rules over their inputs.

    :meth:`ClassOffering.readiness` feeds it from a saved row; the admin create view feeds
    it from the validated form BEFORE anything is written, so an unready class is refused
    without leaving a hero file, gallery files, or activity rows behind. One function, one
    rule set, so the two can never disagree.

    A flexible class needs no dates and no note: the class page says what Flexible means
    on its own. Its one Dates rule is that the window, when it has a last day, is still open.
    """
    description_ok = description_length(description) >= READINESS_MIN_DESCRIPTION_CHARS
    if scheduling_model == "flexible":
        dates_ok = not flexible_window_ended
        dates_hint = "The last day has passed."
    else:
        dates_ok = has_future_session
        dates_hint = "Add at least one date."
    return [
        ReadinessItem(has_hero, "Hero photo", "Add a hero photo.", "hero-preview"),
        ReadinessItem(has_gallery, "Gallery photo", "Add one gallery photo.", "gallery-manager"),
        ReadinessItem(description_ok, "Description", READINESS_DESCRIPTION_HINT, "id_description"),
        ReadinessItem(dates_ok, "Dates", dates_hint, "class-dates"),
        ReadinessItem(capacity >= 1, "Capacity", "Set how many can attend.", "id_capacity"),
    ]


def readiness_error_text(items: list[ReadinessItem], verb: str) -> str:
    """The one-line error naming every failing item: "Not ready to submit: Add at least one date."."""
    hints = " ".join(item.hint for item in items if not item.ok)
    return f"Not ready to {verb}: {hints}"


class LifecycleRefused(ValueError):
    """A lifecycle step the class's state does not allow, carrying the message the portal shows (#1794).

    Raised by the status guards of submit, approve, cancel, archive, restore and unpublish, and by
    :mod:`classes.lifecycle_actions`. A ``ValueError``, so every caller that catches one still does;
    the class screens and the API catch this alone, so any other ``ValueError`` still fails loudly.
    """


class ClassNotReadyError(ValidationError):
    """A submit or publish refused by the readiness checklist.

    Carries the checklist it was computed from, so the view can land on the first step still
    owing an item without reading readiness a second time. To every caller that only wants
    the message it is a plain ``ValidationError``.
    """

    def __init__(self, items: list[ReadinessItem], verb: str) -> None:
        super().__init__(readiness_error_text(items, verb))
        self.items = items


@dataclass(frozen=True)
class PipelineStep:
    """One step of the review pipeline strip (Submitted, the one review step, Live).

    ``state`` is one of ``done`` / ``current`` / ``ahead`` / ``changes_requested``, or
    ``draft`` on the first step of a class never submitted (labelled "In draft", neutral);
    ``detail`` is the tooltip line ("Approved by Sam, Sep 3") and ``note`` carries the
    reviewer's notes when the step is the bouncing one.
    """

    key: str
    label: str
    state: str
    detail: str = ""
    note: str = ""

    @property
    def marker(self) -> str:
        """The plain-text marker for this step, shared by the text email and the page."""
        return {"done": "✓", "current": "●", "draft": "●", "changes_requested": "↩"}.get(self.state, " ")


@dataclass(frozen=True)
class ReviewPipeline:
    """The review pipeline for one class: the strip every page and every review email draws.

    ``muted`` is True for cancelled and archived classes, which render their last known
    strip under a muted headline. ``fill_percent`` is how far the connector fills (up to
    the current or bouncing step).
    """

    steps: tuple[PipelineStep, ...]
    headline: str
    note: str
    is_live: bool
    is_bounced: bool
    muted: bool = False

    @property
    def fill_percent(self) -> int:
        reached = [i for i, step in enumerate(self.steps) if step.state != "ahead"]
        if not reached or len(self.steps) < 2:
            return 0
        return round(100 * max(reached) / (len(self.steps) - 1))

    @property
    def text_line(self) -> str:
        """The one-line bracketed strip for text emails: ``[✓] Submitted  [●] With the guild lead  [ ] Live``."""
        return "  ".join(f"[{step.marker}] {step.label}" for step in self.steps)


def spot_people_note(people: int) -> str:
    """The one sentence buyers read when a spot covers several people (#1842); blank for the usual one."""
    return f"Each spot is for {people} people" if people > 1 else ""


def seat_people_note(people: int) -> str:
    """:func:`spot_people_note` in Register's word, a seat, for the line at its Seats counter; blank for the usual one."""
    return f"1 seat covers {people} people" if people > 1 else ""


def _and_list(names: list[str]) -> str:
    """ "A", "A and B", "A, B and C": one line of names in the order given; "" for none."""
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


class ClassOffering(HeroCropMixin, models.Model):
    #: Who a class not saved yet will list (#780): :attr:`instructor_list` answers with it until the
    #: class has rows. The composer sets it to the author; nothing stores it.
    pending_instructors: Sequence["Member"] = ()

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING = "pending", "Pending Review"
        PUBLISHED = "published", "Published"
        CANCELLED = "cancelled", "Cancelled"
        ARCHIVED = "archived", "Archived"

    class Lifecycle(models.TextChoices):
        """Where a class is, derived from status + approval rows + sessions (never stored)."""

        DRAFT = "draft", "Draft"
        CHANGES_REQUESTED = "changes_requested", "Changes requested"
        AWAITING_GUILD_LEAD = "awaiting_guild_lead", "With guild lead"
        AWAITING_ADMIN = "awaiting_admin", "Awaiting admin"
        UPCOMING = "upcoming", "Upcoming"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        ARCHIVED = "archived", "Archived"

    class SaleKind(models.TextChoices):
        PERCENT = "percent", "Percent off"
        FIXED = "fixed", "Dollar amount off"

    class SchedulingModel(models.TextChoices):
        FIXED = "fixed", "Fixed sessions"
        FLEXIBLE = "flexible", "Flexible (arrange with instructor)"

    class SchedulingType(models.TextChoices):
        SINGLE_SESSION = "single_session", "Single Session"
        SERIES_PACKAGE = "series_package", "Series Package"

    # Eventbrite's listing choices live in core (core.integrations.eventbrite_choices) so the
    # service never imports classes; they stay reachable here, ``offering.EventbriteSyncState``,
    # because every caller, template and spec reads them off the class. Same values and labels,
    # so no migration.
    EventbriteFeePayer: ClassVar[type[eventbrite_choices.EventbriteFeePayer]] = eventbrite_choices.EventbriteFeePayer
    EventbriteSyncState: ClassVar[type[eventbrite_choices.EventbriteSyncState]] = eventbrite_choices.EventbriteSyncState
    EventbriteStage: ClassVar[type[eventbrite_choices.EventbriteStage]] = eventbrite_choices.EventbriteStage
    EventbriteEventStatus: ClassVar[type[eventbrite_choices.EventbriteEventStatus]] = (
        eventbrite_choices.EventbriteEventStatus
    )

    title = models.CharField(max_length=255, help_text="Public class title.")
    # db_default as well as default: the migration applies while the previous release still
    # serves, and its INSERTs omit this column (STANDARDS.md section 10).
    subtitle = models.CharField(
        max_length=150,
        blank=True,
        default="",
        db_default="",
        help_text="Optional plain line shown under the title in the class page hero. Blank shows nothing.",
    )
    slug = models.SlugField(max_length=255, unique=True, help_text="URL slug.")
    category = models.ForeignKey(
        Category, on_delete=models.PROTECT, related_name="classes", help_text="Guild grouping."
    )
    also_listed_under = models.ManyToManyField(
        Category,
        blank=True,
        related_name="also_listed_classes",
        help_text=(
            "Other Class Types this class is listed under, so a joint class shows when people browse "
            "those guilds' classes too (#1375). Listing only: review, editing and payouts follow the "
            "main Class Type."
        ),
    )
    instructor = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="classes",
        null=True,
        blank=True,
        help_text=(
            "The member billing credits for this class: always the first listed instructor (#686). "
            "Set through the instructors list; a direct assignment is overwritten on save."
        ),
    )
    instructors = models.ManyToManyField(
        "membership.Member",
        through="ClassInstructor",
        related_name="taught_classes",
        blank=True,
        help_text=(
            "Everyone who teaches this class, in the order added (#686). Each one gets the instructor's "
            "access to the class; the first is the billing payee."
        ),
    )
    area = models.ForeignKey(
        "membership.Location",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="class_offerings",
        verbose_name="Location",
        help_text="The area of the building it meets in. Its guild page shows the area in use during sessions.",
    )
    description = models.TextField(blank=True, help_text="Class description — markdown-safe.")
    prerequisites = models.TextField(blank=True, help_text="What a student should know/own.")
    materials_included = models.TextField(blank=True, help_text="Included materials.")
    materials_to_bring = models.TextField(blank=True, help_text="What students must bring.")
    safety_requirements = models.TextField(blank=True, help_text="PPE or other safety requirements.")
    age_minimum = models.PositiveIntegerField(null=True, blank=True, help_text="Minimum age.")
    age_guardian_note = models.TextField(blank=True, help_text="Notes about minors / guardians.")
    price_cents = models.PositiveIntegerField(help_text="Full price in cents.")
    sale_enabled = models.BooleanField(
        default=False, help_text="When on, this class shows a sale banner and charges the sale price."
    )
    sale_kind = models.CharField(
        max_length=10,
        choices=SaleKind.choices,
        default=SaleKind.PERCENT,
        help_text="Percent off the full price, or a flat dollar amount off.",
    )
    sale_percent = models.PositiveIntegerField(
        null=True, blank=True, help_text="Percent off (1–99). Used for a percent-off sale."
    )
    sale_amount_cents = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Flat amount off, in cents (edited in dollars). Must be less than the price. "
        "Used for a dollar-amount sale.",
    )
    sale_banner_text = models.CharField(
        max_length=200,
        blank=True,
        default=DEFAULT_SALE_BANNER_TEXT,
        help_text="The headline shown on the sale banner. Leave blank to use the default.",
    )
    sale_allow_discount_codes = models.BooleanField(
        default=False,
        help_text="Off by default — the sale price can't be combined with other offers. "
        "Turn on to let registrants add a discount code on top of the sale.",
    )
    capacity = models.PositiveIntegerField(default=6, help_text="Maximum confirmed registrants.")
    # default and db_default: the column lands while the previous release still serves, and its
    # INSERTs omit it (STANDARDS.md section 10), so the database must fill it in.
    people_per_signup = models.PositiveIntegerField(
        default=1,
        db_default=1,
        validators=[MinValueValidator(1)],
        help_text=(
            "How many people one sign-up covers (#1842). Said to buyers at 2 or more; price, capacity, "
            "the minimum and payouts all count sign-ups."
        ),
    )
    # With price options (#1842 part 2) the class's own price and people above are its first option, and
    # these name it. Capacity, spots left and the minimum then count people (Registration.places).
    standard_option_name = models.CharField(
        max_length=80,
        blank=True,
        default="",
        db_default="",
        help_text="What the class's own price is called beside its price options; blank reads Standard.",
    )
    standard_option_included = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="What the class's own price includes, shown only beside price options.",
    )
    # Nullable on purpose: the column lands while the previous release still serves, and its
    # INSERTs omit it (STANDARDS.md section 10). Null is no minimum (#1182).
    minimum_signups = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "The fewest confirmed signups the class needs to run. Still under it when registration "
            "closes, the class cancels itself and everyone is refunded. Blank is no minimum."
        ),
    )
    # Nullable on purpose: the column lands while the previous release still serves, and its
    # INSERTs omit it (STANDARDS.md section 10). Null is the cutoff switched off.
    registration_cutoff_hours = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=48,
        help_text=(
            "Registration closes this many hours before the first session. "
            "Blank takes sign-ups right up to the start. Ignored for a flexible class."
        ),
    )
    scheduling_model = models.CharField(
        max_length=10,
        choices=SchedulingModel.choices,
        default=SchedulingModel.FIXED,
        help_text="Fixed scheduled sessions or flexible per-student scheduling.",
    )
    flexible_note = models.TextField(blank=True, help_text="Notes when scheduling_model=flexible.")
    # default and db_default: the column lands while the previous release still serves, and its
    # INSERTs omit it (STANDARDS.md section 10), so the database must fill it in.
    flexible_booking_text = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text=(
            "Replaces the standard line on the class page that says how students book a flexible "
            "class. Blank shows the standard line, which names the instructor and the window."
        ),
    )
    # Both nullable on purpose: the columns land while the previous release still serves, and
    # its INSERTs omit them (STANDARDS.md section 10). Blank means "no window" on that end.
    flexible_starts_on = models.DateField(
        null=True,
        blank=True,
        help_text="First day a flexible class runs; blank when the window has no first day.",
    )
    flexible_ends_on = models.DateField(
        null=True,
        blank=True,
        help_text="Last day a flexible class runs; it leaves the catalog the day after. Blank for no last day.",
    )
    scheduling_type = models.CharField(
        max_length=20,
        choices=SchedulingType.choices,
        default=SchedulingType.SINGLE_SESSION,
        help_text=(
            "Single Session: one date, one seat, one payment. "
            "Series Package: one purchase enrolls the registrant in every "
            "scheduled date of this class under a single payment."
        ),
    )
    is_private = models.BooleanField(default=False, help_text="Hidden from public portal; private registration only.")
    private_for_name = models.CharField(max_length=255, blank=True, help_text="Name shown when private.")
    recurring_pattern = models.CharField(max_length=255, blank=True, help_text="Free-text recurrence description.")
    image = models.ImageField(
        upload_to="classes/images/",
        blank=True,
        validators=[validate_image_size],
        help_text="Hero image.",
    )
    hero_cropped = models.ImageField(
        upload_to="classes/hero-crops/",
        # Nullable on purpose: the column lands while the previous release still serves,
        # and its INSERTs omit it (STANDARDS.md section 10). Code writes "" when cleared.
        null=True,
        blank=True,
        help_text=(
            "The hero image cut to the composer's crop box. Rendered by save() whenever the box or the "
            "image changes and shown in place of the image wherever the class's own photo appears; "
            "empty when there is no box."
        ),
    )

    def get_hero_image_field_name(self) -> str:
        return "image"

    @property
    def hero_object_position(self) -> str:
        """CSS ``object-position`` for the photo :attr:`hero_image_url` returns.

        With a cropped copy the copy IS the box, so it sits at its centre: the box centre
        the mixin computes is a point on the source, and on any frame that is not 16:9 it
        would drag the visible region off what the instructor framed. Without a copy the
        mixin's answer stands: the box centre on the original, a focal point, or the default.
        """
        if self.hero_cropped:
            return "50% 50%"
        return super().hero_object_position

    @property
    def hero_aspect_ratio(self) -> str:
        """CSS ``aspect-ratio`` for the class page banner: the shape of the photo it shows.

        The banner shows the whole photo (``object-fit: contain``) in a frame of the
        photo's own shape, so the composer's crop box is exactly what the page shows.
        Never opens a file on a page view: with a cropped copy the ratio is the stored
        box's, ``"W / H"`` from ``hero_crop_w`` and ``hero_crop_h``, because
        :meth:`render_hero_crop` cuts the copy to exactly that box and
        ``_sync_hero_crop_copy`` keeps the two in step (a box clamped at the image's edge
        differs by the clamped pixels, which only shows as a thin backdrop bar). With an
        upload and no copy the file's size is read once and memoised in the cache under
        the storage name, which is unique per upload (``file_overwrite`` is off), so the
        entry never goes stale. ``"16 / 9"`` (the crop box's own shape) when there is no
        uploaded file (none) or when the file cannot be read. A
        copy with no box should not happen; it falls through to the file read.
        """
        if self.hero_cropped and self.hero_crop_w and self.hero_crop_h:
            return f"{self.hero_crop_w} / {self.hero_crop_h}"
        photo = self.hero_cropped or self.image
        if not photo:
            return "16 / 9"
        return cast(str, cache.get_or_set(f"hero-ratio:{photo.name}", lambda: self._read_hero_ratio(photo), None))

    @staticmethod
    def _read_hero_ratio(photo: ImageFieldFile) -> str:
        """``"W / H"`` read from the stored file, or ``"16 / 9"`` when it cannot be read.

        The same guards ``hero_object_position`` uses to read a size: a file missing from
        storage, or one Pillow cannot parse (no dimensions), gives the default.
        """
        try:
            width, height = photo.width, photo.height
        except (FileNotFoundError, ValueError, AttributeError, OSError):
            return "16 / 9"
        if not (width and height):
            return "16 / 9"
        return f"{width} / {height}"

    def focal_point_on_source(self, x_pct: int, y_pct: int) -> tuple[int, int]:
        """A focal point picked on the cropped copy, mapped into the original's coordinates.

        The class page shows the copy and the Adjust tool's save drops it, so a point picked
        on the copy has to be re-expressed on the original the page then shows, or the
        banner jumps. Through the box: the copy is the box, so a point P percent across it
        sits at ``hero_crop_x + P% of hero_crop_w`` on the source, read as a percentage of
        the source width; likewise for y. Clamped to 0..100. Unchanged when there is no
        copy, no box, or the source dimensions cannot be read.
        """
        if not (self.hero_cropped and self.hero_crop_w and self.hero_crop_h):
            return x_pct, y_pct
        try:
            src_w, src_h = self.image.width, self.image.height
        except (FileNotFoundError, ValueError, AttributeError, OSError):
            return x_pct, y_pct
        if not (src_w and src_h):
            return x_pct, y_pct
        x = round(((self.hero_crop_x or 0) + x_pct / 100 * self.hero_crop_w) / src_w * 100)
        y = round(((self.hero_crop_y or 0) + y_pct / 100 * self.hero_crop_h) / src_h * 100)
        return min(max(x, 0), 100), min(max(y, 0), 100)

    def _hero_source_bytes(self) -> bytes:
        """The uploaded hero file's bytes, whether it is a fresh upload or already in storage.

        Opens and closes the way ``ImageField.width`` does: a file that was closed (one
        loaded from storage) is closed again afterwards, and one that was open (an upload
        on its way to storage) is left open for the write that follows.
        """
        was_closed = self.image.closed
        self.image.open("rb")
        try:
            return self.image.read()
        finally:
            if was_closed:
                self.image.close()

    def render_hero_crop(self) -> None:
        """Cut ``hero_cropped``, the hero image inside the crop box, or clear it.

        The composer stores the box as pixels on the uploaded file, so this cuts exactly
        that rectangle (:func:`core.images.cut_hero_crop`, shared with the event hero:
        clamped to the image's edges, the source format kept) and stores the result
        through the field's storage under ``classes/hero-crops/``, so the same code serves
        the local filesystem and R2. With no uploaded image, no real box (the Adjust
        tool's focal point has width and height 0), a box that lies off the image or a
        file Pillow cannot read, the copy is cleared instead: every surface then shows
        the original again. Writes storage only; the caller saves the row.
        """
        if not (self.image and self.hero_crop_w and self.hero_crop_h):
            self.hero_cropped = ""
            return
        assert self.image.name  # a truthy FieldFile is one with a name, checked above
        box = (self.hero_crop_x or 0, self.hero_crop_y or 0, self.hero_crop_w, self.hero_crop_h)
        try:
            copy = cut_hero_crop(self._hero_source_bytes(), box, stem=Path(self.image.name).stem)
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            logger.warning("hero crop skipped for ClassOffering %s: %s", self.pk, exc)
            self.hero_cropped = ""
            return
        if copy is None:
            self.hero_cropped = ""
            return
        assert copy.name  # cut_hero_crop names its file
        self.hero_cropped.save(copy.name, copy, save=False)

    def _sync_hero_crop_copy(self, old: ClassOffering | None, image_changed: bool) -> bool:
        """Cut or drop the cropped copy when the box or the image changed; True when it did.

        Called from ``save()`` once the box has followed any downsize. The copy follows the
        box and the image, and only them, so an ordinary save never touches storage. A new
        image clears the box, so the copy goes with it; a box that moved is cut again; a
        focal point (no box) drops the copy. A new row renders when it arrives with a box.

        The old copy's file is only noted here; :meth:`_remove_replaced_hero_copy` deletes it once
        the row is written, so a save that fails (a value the column cannot hold) leaves the row
        and the file it names in step rather than pointing the live banner at a deleted file.
        """
        if old is None:
            box_changed = bool(self.hero_crop_w and self.hero_crop_h)
        else:
            box_changed = self.hero_crop_box != old.hero_crop_box
        if not (image_changed or box_changed):
            return False
        before = ""
        if self.pk:
            before = type(self)._default_manager.filter(pk=self.pk).values_list("hero_cropped", flat=True).first() or ""
        self.render_hero_crop()
        if before and before != (self.hero_cropped.name or ""):
            self._replaced_hero_copy = before
        return True

    def _remove_replaced_hero_copy(self) -> None:
        """Delete the copy this save replaced once its transaction commits, unless another row still shows it.

        Called after the row is written: a save that raised never gets here, so its copy stays.
        With no transaction open (requests are not atomic) the delete runs at once.
        """
        replaced = getattr(self, "_replaced_hero_copy", "")
        if not replaced:
            return
        self._replaced_hero_copy = ""
        delete_after_commit(type(self), "hero_cropped", replaced)

    # The catalog card is a 150px strip, not the 16:9 banner, so it gets its own focal
    # point. Null on both means "follow the banner" (see ``card_object_position``), which
    # is what every existing class does until an instructor deliberately overrides it.
    card_focus_x = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Horizontal focal point for the catalog card, 0 to 100. Null follows the banner.",
    )
    card_focus_y = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Vertical focal point for the catalog card, 0 to 100. Null follows the banner.",
    )

    @property
    def card_object_position(self) -> str:
        """CSS ``object-position`` for the 150px catalog card.

        Falls back to :attr:`hero_object_position` (and through it to ``"50% 50%"``) when no
        card override is stored, so the card follows whatever the banner tool chose, focal
        point mode included. That fallback is the fix for the catalog ignoring the detail
        page's Adjust sliders: the card no longer gates on ``hero_crop_w``.
        """
        if self.card_focus_x is None or self.card_focus_y is None:
            return self.hero_object_position
        return f"{self.card_focus_x}% {self.card_focus_y}%"

    video_url = models.URLField(
        blank=True,
        max_length=500,
        help_text=(
            "Optional video link from YouTube, Instagram, or Facebook. A YouTube link plays right on the "
            "public class page; an Instagram or Facebook link shows a card that opens the video on their site."
        ),
    )
    # The three video_thumbnail columns are written only by classes.video_thumbnails (the
    # fetch_video_thumbnails job), never inside a page request. Nullable or db-defaulted on
    # purpose: the columns land while the previous release still serves (STANDARDS.md section 10).
    video_thumbnail = models.ImageField(
        upload_to=VIDEO_THUMBNAIL_PREFIX,
        null=True,
        blank=True,
        help_text=(
            "The Instagram post's picture, copied into our storage by the video thumbnail job and shown "
            "on the class page's Watch card. Empty until fetched, and for any other kind of link."
        ),
    )
    video_thumbnail_source_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "The video link the picture was taken from, or last tried. When it no longer matches the "
            "video link, the picture is stale: the page hides it and the job fetches again."
        ),
    )
    video_thumbnail_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the job last tried to fetch the picture. A failed try waits a day before the next.",
    )

    @property
    def video_thumbnail_for_link(self) -> ImageFieldFile | None:
        """The stored picture when it belongs to the current video link, else None.

        A picture taken from an earlier link stays on the row until the job runs, so the
        page asks this instead of reading the column: an edited link shows the text card
        until its own picture lands, never the old post's picture.
        """
        if not self.video_thumbnail:
            return None
        if self.video_thumbnail_source_url != self.video_url.strip():
            return None
        return self.video_thumbnail

    requires_model_release = models.BooleanField(
        default=False, help_text="When on, registrants also sign photo release."
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT, help_text="Lifecycle status."
    )
    created_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Member who authored this class.",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Admin user who approved publication.",
    )
    published_at = models.DateTimeField(null=True, blank=True, help_text="Stamp on first publish.")
    cancelled_at = models.DateTimeField(
        null=True, blank=True, help_text="When this class was cancelled (status CANCELLED)."
    )
    cancelled_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Member who cancelled this class, when known.",
    )
    cancellation_reason = models.CharField(
        max_length=300,
        blank=True,
        help_text="Why the class was cancelled. Emailed to everyone registered.",
    )
    channel_announced_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When this class was announced (or silently marked announced) in the Discord #classes "
            "channel. NULL = not yet announced; the 15-minute announcer picks it up once it is "
            "publicly bookable. The stamp survives unpublish/republish so a class never re-announces."
        ),
    )
    dates_changed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the instructor last changed this live class's dates (#1740). Anyone signed up "
            "before it can cancel for a full refund until the first session. NULL = never changed."
        ),
    )
    share_token = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text=(
            "The random key in this class's unlisted preview link, /classes/share/<token>/ (#1433). "
            "NULL = Private: only the people who can already preview the class see it. A new "
            "token is minted each time the preview is shared or its link is reset."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    legacy_cms_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Drupal node UUID from classes.pastlives.space. Empty on manually-created offerings.",
    )
    class_record = models.ForeignKey(
        ClassRecord,
        on_delete=models.PROTECT,
        blank=True,
        related_name="runs",
        help_text=(
            "The class this run belongs to (#1260). Set on first save from a run of the same "
            "class, or a new class when there is none."
        ),
    )
    grouping_key = models.CharField(
        max_length=255,
        blank=True,
        db_index=True,
        help_text=(
            "Links the same class offered on multiple dates into one public catalog card. "
            "Derived from the normalized title + category on save; empty offerings stand alone."
        ),
    )
    welcome_email_enabled = models.BooleanField(
        default=False,
        help_text="When on, every new registrant also receives the instructor's welcome email.",
    )
    welcome_email_subject = models.CharField(
        max_length=200, blank=True, help_text="Subject line for the instructor's welcome email."
    )
    welcome_email_body = models.TextField(
        blank=True,
        help_text=(
            "The welcome message sent to each new registrant. Supports rich text formatting. "
            "Links work too, such as a form to fill out before class."
        ),
    )
    welcome_email_updated_at = models.DateTimeField(
        null=True, blank=True, help_text="When the welcome email content was last edited."
    )
    # Eventbrite listing (#652). Every column has a db_default: the migration applies while the
    # previous release still serves, and its INSERTs omit these columns (STANDARDS.md section 10).
    eventbrite_enabled = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name="Also sell on Eventbrite",
        help_text="List this class on Eventbrite too. Seats stay in step with this site. Not offered for flexible classes.",
    )
    eventbrite_fee_payer = models.CharField(
        max_length=10,
        choices=EventbriteFeePayer.choices,
        default=EventbriteFeePayer.BUYER,
        db_default=EventbriteFeePayer.BUYER,
        verbose_name="Who pays Eventbrite's fee",
        help_text="Whether Eventbrite's fee is added on top of the class price or taken out of it.",
    )
    # Eventbrite's own browse lists (#716), stored as its IDs; blank sends neither field.
    eventbrite_category = models.CharField(
        max_length=8,
        choices=EventbriteCategory.choices,
        blank=True,
        default="",
        db_default="",
        verbose_name="Eventbrite category",
        help_text="Where Eventbrite files this class when people browse. Optional.",
    )
    eventbrite_subcategory = models.CharField(
        max_length=8,
        choices=EventbriteSubcategory.choices,
        blank=True,
        default="",
        db_default="",
        verbose_name="Eventbrite subcategory",
        help_text="A narrower spot inside the Eventbrite category. Optional; pick the category first.",
    )
    eventbrite_event_id = models.CharField(
        max_length=64, blank=True, default="", db_default="", help_text="The Eventbrite event ID. Blank until listed."
    )
    eventbrite_ticket_class_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text="The Eventbrite ticket type that sells this class's seats. Blank until listed.",
    )
    eventbrite_sync_state = models.CharField(
        max_length=10,
        choices=EventbriteSyncState.choices,
        default=EventbriteSyncState.IDLE,
        db_default=EventbriteSyncState.IDLE,
        help_text="Where this class's Eventbrite listing stands.",
    )
    eventbrite_sync_error = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="Why the last Eventbrite push failed or is still pending. Blank when it went through.",
    )
    eventbrite_synced_at = models.DateTimeField(
        null=True, blank=True, help_text="When the Eventbrite listing last synced."
    )
    # The class photo is the photo every channel uses. Eventbrite keeps its own copy of the main
    # image, so the sync remembers which file it sent and sends the class photo again once it changes.
    eventbrite_logo_image = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text="The class photo last sent as the Eventbrite event's main image. Blank until one is sent.",
    )
    # plfog publishes an Eventbrite event at most once per listing (#720): a published event that
    # reads draft again was taken down outside plfog, and a sync never republishes it.
    eventbrite_published = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name="Published on Eventbrite by plfog",
        help_text="plfog has published this class's Eventbrite event. A draft after that was taken down outside plfog and is never republished.",
    )
    # Who agreed to Eventbrite's selling rules for this class, and when (#725). Turning the
    # switch on needs the agreement; a class switched on before it asks on its next save.
    # ``default=None`` beside ``db_default``: an unsaved class reads None, not a DatabaseDefault.
    eventbrite_rules_agreed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        related_name="+",
        verbose_name="Agreed to Eventbrite's rules",
        help_text="Who ticked I agree to Eventbrite's selling rules for this class. Blank until someone does.",
    )
    eventbrite_rules_agreed_at = models.DateTimeField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        verbose_name="Agreed to Eventbrite's rules on",
        help_text="When Eventbrite's selling rules were agreed to for this class. Blank until they are.",
    )

    # What Eventbrite itself says of the listing (#1438), read once a day by check_eventbrite_listings.
    # Counts only: no buyer's name or email. Each column has a db_default (STANDARDS.md section 10).
    eventbrite_status = models.CharField(
        max_length=20,
        choices=eventbrite_choices.EventbriteEventStatus.choices,
        blank=True,
        default="",
        db_default="",
        verbose_name="Eventbrite status",
        help_text="The listing's status on Eventbrite when last checked: live, draft, ended and so on. Blank until checked.",
    )
    eventbrite_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        verbose_name="Last checked on Eventbrite",
        help_text="When plfog last read this listing's status and orders from Eventbrite.",
    )
    eventbrite_placed_orders = models.PositiveIntegerField(
        default=0,
        db_default=0,
        verbose_name="Placed orders",
        help_text="Orders finished on Eventbrite (its active orders) when last checked.",
    )
    eventbrite_attendees = models.PositiveIntegerField(
        default=0,
        db_default=0,
        verbose_name="Attendees",
        help_text="Tickets in placed Eventbrite orders, less refunded and cancelled ones, when last checked.",
    )
    eventbrite_cancelled_orders = models.PositiveIntegerField(
        default=0,
        db_default=0,
        verbose_name="Refunded or cancelled",
        help_text="Eventbrite orders refunded or cancelled (its inactive orders) when last checked.",
    )
    eventbrite_newest_order_at = models.DateTimeField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        verbose_name="Newest order",
        help_text="When the newest placed Eventbrite order was made. Blank when there is none.",
    )

    # A class leaves its space open unless the instructor says otherwise (#512 part 4).
    space_open = space_open_field(default=True)
    space_note = space_note_field()

    objects = ClassOfferingQuerySet.as_manager()

    @property
    def scoped_discount_codes(self) -> "DiscountCodeQuerySet":
        """This class's own codes and its instructor's (#764), by code: what the per class section lists."""
        return DiscountCode.objects.scoped_to(self).select_related("class_offering", "instructor").order_by("code")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["legacy_cms_id"],
                condition=models.Q(legacy_cms_id__gt=""),
                name="uq_classoffering_legacy_cms_id",
            ),
        ]

    def __str__(self) -> str:
        return self.title

    def describe_activity(self, activity: SiteActivity) -> ActivityLine:
        """The Activity Feed's line for a row about this class (#1330): what happened, and to which class."""
        return ActivityLine(headline=f"{activity.get_kind_display()}: {self.title}")

    def describe_activity_log(self, activity: SiteActivity) -> ActivityLine:
        """:meth:`describe_activity` for the Discord activity log.

        An approval publishes the class (#1183) and its publish row stays off Discord, so the
        approval's line says both.
        """
        if activity.kind == activity.Kind.CLASS_APPROVED:
            return ActivityLine(headline=f"Class approved and published: {self.title}")
        return self.describe_activity(activity)

    @property
    def activity_url(self) -> str:
        """The class's page in the teaching portal, for the activity log's link (#1330)."""
        from django.urls import reverse

        return reverse("classes:teach_class_detail", args=[self.pk])

    @property
    def public_path(self) -> str:
        """This run's public page: its class's (#1260), or its own until a save files it under one.

        A Retired class's page is its Class Type's, so every link and old address reaches it in one hop.
        A run nobody may see yet (a draft, a private run) keeps its class's address.
        """
        from django.urls import reverse

        record = self.class_record
        shown = self.status in (self.Status.PUBLISHED, self.Status.ARCHIVED) and not self.is_private
        if record is not None and shown and record.is_retired_now():
            return reverse("classes:public_category", kwargs={"slug": self.category.slug})
        slug = record.slug if record is not None else self.slug
        return reverse("classes:public_class_detail", kwargs={"slug": slug})

    @property
    def register_kwargs(self) -> dict[str, str | int]:
        """The register, success and cancelled routes' arguments: this run under its class's address (#1260)."""
        record = self.class_record
        return {"class_slug": record.slug if record is not None else self.slug, "pk": self.pk}

    @property
    def register_path(self) -> str:
        """This run's register page, under its class's address (#1260)."""
        from django.urls import reverse

        return reverse("classes:register", kwargs=self.register_kwargs)

    @property
    def public_url(self) -> str:
        """Absolute URL of this run's public page, its class's (on the book surface)."""
        from classes.emails import _absolute_url

        return _absolute_url(self.public_path)

    @property
    def is_shared_by_link(self) -> bool:
        """Whether anyone with the preview's share link may see it (#1433); False is Private."""
        return self.share_token is not None

    @property
    def share_url(self) -> str:
        """Absolute URL of the unlisted preview link (#1433), on the book surface, or "" while Private."""
        if self.share_token is None:
            return ""
        from django.urls import reverse

        from classes.emails import _absolute_url

        return _absolute_url(reverse("classes:class_shared_preview", kwargs={"token": self.share_token}))

    def set_link_sharing(self, *, anyone_with_link: bool) -> None:
        """Set the preview's Access (#1433): Private, or Anyone with the link.

        Private clears the token, so the old link returns 404. Switching to Anyone mints a
        fresh token, never the old one; choosing Anyone while already shared keeps the live
        link, so resubmitting the form cannot break a link someone was already sent.

        Args:
            anyone_with_link: True for Anyone with the link, False for Private.
        """
        if not anyone_with_link:
            self.share_token = None
            self.save(update_fields=["share_token", "updated_at"])
        elif not self.is_shared_by_link:
            self._mint_share_token()

    def reset_share_link(self) -> str:
        """Swap the share link for a new one (#1433): the old one returns 404.

        Returns:
            The new token.

        Raises:
            ValueError: the preview is Private, so there is no link to reset.
        """
        if not self.is_shared_by_link:
            raise ValueError(f"Class offering {self.pk} is Private; there is no share link to reset.")
        return self._mint_share_token()

    def _mint_share_token(self) -> str:
        """Save a new random share token and return it."""
        self.share_token = secrets.token_urlsafe(32)
        self.save(update_fields=["share_token", "updated_at"])
        return self.share_token

    @property
    def qr_url(self) -> str:
        """Stable, slug-independent permalink the QR encodes — it redirects to the current
        public page, so a printed QR keeps working even after the class's slug changes."""
        from django.urls import reverse

        from classes.emails import _absolute_url

        return _absolute_url(reverse("classes:class_permalink", kwargs={"pk": self.pk}))

    def qr_svg(self) -> str:
        """Inline, CSS-scalable SVG QR of the class's stable permalink (crisp at any print size)."""
        from membership.qr import qr_svg as render_qr

        return render_qr(self.qr_url)

    def qr_png_bytes(self) -> bytes:
        """PNG bytes of the same QR — a raster download for print/handout."""
        from membership.qr import qr_png_bytes as render_png

        return render_png(self.qr_url)

    def share_discount_codes(self) -> "DiscountCodeQuerySet":
        """The codes Share & Print may put in a QR (#1452): this class's own and its instructors', live.

        Site wide codes are left off: they work on every class, so a flyer has no reason to carry one.
        """
        return DiscountCode.objects.scoped_to(self).live().order_by("code")

    def share_link(self, code: "DiscountCode | None" = None) -> str:
        """The link Share & Print's QR encodes: :attr:`qr_url`, carrying ``code`` when one is picked (#1452).

        The class page hands ``?discount_code=`` to Register, which only fills its code box with it;
        Register's own validation still decides the price.
        """
        if code is None:
            return self.qr_url
        from urllib.parse import urlencode

        return f"{self.qr_url}?{urlencode({'discount_code': code.code})}"

    def share_print_path(self, code: "DiscountCode") -> str:
        """This class's Share & Print with ``code`` already picked (#1452): the Discount Codes pages' QR & Flyer.

        The composer lands on its last step, where the card sits; the live class page ignores
        ``step``. The page checks the code again, so a stale link opens the plain card.
        """
        from urllib.parse import urlencode

        from django.urls import reverse

        from classes.composer import STEP_COUNT

        query = urlencode({"step": STEP_COUNT, "qr_code": code.code})
        return f"{reverse('classes:teach_class_edit', args=[self.pk])}?{query}#share-print"

    @property
    def marketing_unlocked(self) -> bool:
        """True once the class may be marketed in print: the flyer and the QR downloads.

        Published is the end of the review pipeline (the guild lead and admin gates both
        cleared), so a flyer never advertises a class that could still be changed or
        refused. :attr:`marketing_locked_reason` is the one sentence the refused views and
        the share card both show while this is False, so the explanation cannot drift
        between them. Admins may still open a draft's flyer; that override is a request
        concern and lives in ``membership.permissions.can_print_class_marketing``.
        """
        return self.status == self.Status.PUBLISHED

    @property
    def marketing_locked_reason(self) -> str:
        """The one sentence saying why the flyer and QR downloads are unavailable right now.

        A class still on its way to publication will unlock, so it is told when. A cancelled
        or archived class was (or could have been) published and will not unlock again, so
        promising "once it is published" to its instructor would be false. Each state's
        sentence lives here and nowhere else: the refused views and the share card both
        read this.
        """
        if self.status == self.Status.CANCELLED:
            return "This class is cancelled, so the flyer and QR downloads are no longer available."
        if self.status == self.Status.ARCHIVED:
            return "This class is archived, so the flyer and QR downloads are no longer available."
        return "The printable flyer and QR downloads unlock once this class is approved and published."

    @property
    def welcome_email_ready(self) -> bool:
        """True when the instructor welcome email is enabled and has subject + body.

        The send path checks this so an enabled-but-empty welcome email never goes out.
        """
        return bool(
            self.welcome_email_enabled and self.welcome_email_subject.strip() and self.welcome_email_body.strip()
        )

    def announcement_recipients(self, *, include_waitlist: bool = False) -> list["Registration"]:
        """Registrations to notify for a class announcement — the roster behind the composer.

        Every CONFIRMED registrant (and, when ``include_waitlist`` is set, every WAITLISTED
        one too). A registrant with a linked user account gets the in-app bell + push + email;
        an email-only registrant (guest checkout, no account) can only be reached by email.
        Both kinds are returned here — the caller splits them by ``member`` + ``member.user``.
        Ordered confirmed-before-waitlisted, then by name, for a stable checklist.

        Args:
            include_waitlist: When True, waitlisted registrants join the confirmed ones.

        Returns:
            The matching :class:`Registration` rows, each a person to notify.
        """
        statuses = [Registration.Status.CONFIRMED]
        if include_waitlist:
            statuses.append(Registration.Status.WAITLISTED)
        return list(
            self.registrations.filter(status__in=statuses)
            .select_related("member__user")
            .order_by("status", "first_name", "last_name")
        )

    def save(self, *args, **kwargs) -> None:
        from django.conf import settings

        delete_orphan_on_replace(self, "image")
        creating = self._state.adding
        old = None
        image_changed = False
        # If the hero image is changing, also clear the stale crop box.
        if self.pk:
            try:
                old = (
                    type(self)
                    ._default_manager.only(
                        "image",
                        "grouping_key",
                        "category_id",
                        "title",
                        "description",
                        *HERO_CROP_FIELDS,
                        *_CLASS_STATE_INPUTS,
                    )
                    .get(pk=self.pk)
                )
            except type(self).DoesNotExist:
                old = None
            new_name = getattr(self.image, "name", "") or ""
            old_name = getattr(getattr(old, "image", None), "name", "") or ""
            image_changed = old is not None and old_name != new_name
            if old is not None and old_name and old_name != new_name:
                # Once a replaced file has left storage, a later upload of the same name can
                # get that storage name back; the memoised ratio under that name
                # (hero_aspect_ratio) would then describe the old photo.
                cache.delete(f"hero-ratio:{old_name}")
                self.hero_crop_x = None
                self.hero_crop_y = None
                self.hero_crop_w = None
                self.hero_crop_h = None
        scale = normalize_field_if_uploaded(self, "image", settings.IMAGE_MAX_LONG_EDGE_HERO)
        # The composer's create mode crops the photo the browser showed, the original
        # file; once that upload is downsized to the cap, the box shrinks with it.
        self.scale_hero_crop(scale)
        copy_changed = self._sync_hero_crop_copy(old, image_changed)

        # Keep the catalog grouping key in sync with the title/category so every
        # run of the same class — single one-offs AND multi-session series alike —
        # collapses into one public card. The card lists each run as its own
        # bookable option (a single date, or a full multi-session date-set), each
        # keeping its own seats. Series no longer opt out of grouping: two runs of
        # the same series (e.g. Blacksmithing 101 offered Jun 5–19 and again
        # Jul 11–25) should read as "one class, two date-set options" — one card,
        # not two.
        from classes.grouping import grouping_key_for

        self.grouping_key = grouping_key_for(self.title, self.category_id)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and {"title", "category", "category_id"} & set(update_fields):
            kwargs["update_fields"] = [*update_fields, "grouping_key"]
        self._join_class_record(kwargs)
        if old is not None and (update_fields is None or {"title", "category", "category_id"} & set(update_fields)):
            self._refuse_another_classes_title(old.grouping_key)
        # The Adjust tool saves only the four crop columns; the copy it cleared must land too.
        if update_fields is not None and copy_changed:
            kwargs["update_fields"] = [*kwargs["update_fields"], "hero_cropped"]

        super().save(*args, **kwargs)
        self._remove_replaced_hero_copy()

        # ``update_fields`` that omits the category writes no category, however dirty the
        # in-memory instance is, so acting on the difference would repoint a gate the
        # database never moved and mail a lead about a class still filed elsewhere.
        category_written = update_fields is None or bool({"category", "category_id"} & set(update_fields))
        if old is not None and old.category_id != self.category_id and category_written:
            self._repoint_open_guild_lead_gate()
        if old is not None:
            self._carry_to_class(old, update_fields)
            self._queue_google_calendar_sync(old, update_fields)
            self._join_matching_class(old, update_fields)
        self._refresh_class_state(old)

        if creating:
            from classes import activity

            activity.log(CmsActivity.Kind.CLASS_CREATED, class_offering=self)

        self._sync_payee()

    def _queue_google_calendar_sync(self, old: "ClassOffering", update_fields: Iterable[str] | None) -> None:
        """Queue the Google Calendar reconcile of this class's dates when this save changed what the Public calendar
        shows (#1512).

        A change of ``status`` or ``is_private`` (every publish, the split runs included, unpublish, cancel, archive,
        restore and the private flip), and on a live public class a change of title or description. Only what this
        save wrote counts, as :meth:`_refresh_class_state` reads it: a narrow save that leaves a column out never
        wrote it, however the instance reads. The task decides insert, update or delete per date, so a save that
        changes nothing Google shows costs one task row and no API call.
        """
        written = None if update_fields is None else set(update_fields)

        def changed(field: str) -> bool:
            return (written is None or field in written) and getattr(old, field) != getattr(self, field)

        live = self.status == self.Status.PUBLISHED and not self.is_private
        if changed("status") or changed("is_private") or (live and (changed("title") or changed("description"))):
            from classes.tasks import sync_class_google_events
            from core.tasks import enqueue_on_commit

            enqueue_on_commit(sync_class_google_events, self.pk)

    def _join_matching_class(self, old: "ClassOffering", update_fields: Iterable[str] | None) -> None:
        """A fresh class's only run, published, joins the class it duplicates (#1617, ``classes.folding``).

        Run when this save published the run of a class that has never been live: its only run, the
        class never yet Scheduled or Between runs (``state_changed_at`` unset), the run never posted to
        #classes and holding no signup. So a Duplicate's first publish joins, while an established class
        unpublished and approved again, or sent back for changes and resubmitted, stays as it is.

        It joins :func:`classes.folding.class_to_join`: the oldest class with the same Class Type,
        instructors, description and base title, in any state (a Retired one comes back), else the
        oldest with a date to book. The run moves there and takes the class's title, the fresh class's
        address redirects to it, and a survivor titled with old dates is renamed to its base title. The
        fold sends nothing itself: this publish's own Google Calendar task reads the new title, each
        other renamed live run is queued as a title edit queues it, and the class's posts are refreshed.
        """
        written = update_fields is None or "status" in update_fields
        if not (written and old.status != self.Status.PUBLISHED and self.status == self.Status.PUBLISHED):
            return
        own_class_id = self.class_record_id
        if type(self)._default_manager.filter(class_record_id=own_class_id).exclude(pk=self.pk).exists():
            return
        record = ClassRecord.objects.get(pk=own_class_id)
        if record.state != ClassRecord.State.RETIRED or record.state_changed_at is not None:
            return
        if self.channel_announced_at is not None or self.registrations.exists():
            return
        from django.apps import apps

        from classes import folding

        now = timezone.now()
        target_id = folding.class_to_join(apps, self.pk, now)
        if target_id is None:
            return
        result = folding.fold(apps, target_id, [own_class_id], now)
        moved = type(self)._default_manager.only("title", "grouping_key").get(pk=self.pk)
        self.title, self.grouping_key = moved.title, moved.grouping_key
        self.class_record = ClassRecord.objects.get(pk=target_id)

        from classes.tasks import sync_class_google_events
        from core.tasks import enqueue_on_commit
        from social.tasks import refresh_class_posts

        renamed_live = (
            type(self)
            ._default_manager.filter(pk__in=result.renamed_run_ids, status=self.Status.PUBLISHED, is_private=False)
            .exclude(pk=self.pk)
            .values_list("pk", flat=True)
        )
        for run_id in renamed_live:
            enqueue_on_commit(sync_class_google_events, run_id)
        enqueue_on_commit(refresh_class_posts, target_id)

    def _refresh_class_state(self, old: "ClassOffering | None") -> None:
        """Recompute the class's state when this save published, cancelled, archived or moved the run (#1260)."""
        if self.class_record_id is None:
            return
        joined = self.__dict__.pop("_joined_a_class", False)  # filed under a class by this save
        unchanged = old is not None and all(
            getattr(old, field) == getattr(self, field) for field in _CLASS_STATE_INPUTS
        )
        if unchanged and not joined:
            return
        record = ClassRecord.objects.get(pk=self.class_record_id)
        published_now = self.status == self.Status.PUBLISHED and (old is None or old.status != self.Status.PUBLISHED)
        if published_now and record.no_longer_offered:
            record.offer_again(None)  # publishing a new run brings the class back (Felix, 2026-11-20)
        else:
            record.refresh_state()

    def _carry_to_class(self, old: "ClassOffering", update_fields: Iterable[str] | None) -> None:
        """Title and Class Type belong to the class (#1260): an edit on one run is made on the class and every run.

        One UPDATE for the class and one for its other runs, so every run of a class keeps one
        title, one Class Type and so one ``grouping_key``, and the catalog shows it on one card.
        Only what this save wrote counts: a narrow save that leaves the title or the Class Type
        out writes neither, however the instance reads. Another run already listed on Eventbrite
        goes back to the retry set when the title changes, so its listing gets the new name.
        """
        written = None if update_fields is None else set(update_fields)
        changed: dict[str, Any] = {}
        if (written is None or "title" in written) and old.title != self.title:
            changed["title"] = self.title
        if (written is None or {"category", "category_id"} & written) and old.category_id != self.category_id:
            changed["category_id"] = self.category_id
        if not changed:
            return
        ClassRecord.objects.filter(runs=self).update(**changed)
        others = type(self)._default_manager.filter(class_record_id=self.class_record_id).exclude(pk=self.pk)
        if "title" in changed:
            others.mark_eventbrite_edit_saved()
        others.update(**changed, grouping_key=self.grouping_key)
        if "category_id" in changed:
            # ``update`` skips ``save``, so each moved run in review is re-asked here (#1183).
            for run in others.filter(status=self.Status.PENDING).select_related("category"):
                run._repoint_open_guild_lead_gate()

    def other_upcoming_runs(self) -> "ClassOfferingQuerySet":
        """This class's other public dates that have not started, soonest first (#1898).

        Each date is its own run with its own price, so a price edit here reaches none of these
        unless whoever edits it says so.
        """
        runs = type(self).objects.bookable().exclude(pk=self.pk)
        return runs.filter(class_record_id=self.class_record_id, class_record__isnull=False)

    @property
    def short_dates(self) -> str:
        """This run's dates in a few words ("Feb 7", "Oct 2, Oct 9"), or "Flexible" when it has none set (#1898)."""
        from classes.templatetags.classes_tags import session_dates

        return "Flexible" if self.is_flexible else session_dates(self.sessions.all())

    def carry_price_to(self, runs: "Iterable[ClassOffering]") -> None:
        """Give this run's price to ``runs``, other dates of its class (#1898).

        One UPDATE, and a date listed on Eventbrite goes back to the retry set so its ticket gets the
        new price. What anyone already paid is on their own signup and never moves. The caller says
        which dates, because it knows which ones the person saving may edit.
        """
        pks = [run.pk for run in runs]
        others = type(self).objects.filter(pk__in=pks).exclude(price_cents=self.price_cents)
        with transaction.atomic():
            others.mark_eventbrite_edit_saved()
            others.update(price_cents=self.price_cents, updated_at=timezone.now())

    def clean(self) -> None:
        """A run may not take a title another class in its Class Type already holds (#1260)."""
        super().clean()
        stored_key = type(self)._default_manager.filter(pk=self.pk).values_list("grouping_key", flat=True).first()
        self._refuse_another_classes_title(stored_key)

    def _refuse_another_classes_title(self, stored_key: str | None) -> None:
        """Raise when this run's new title, as ``grouping_key`` normalizes it, is another class's in its Class Type.

        Renaming class X to class Y's name would hand X's runs Y's key, and every surface that
        still groups by key would show and book Y's dates on X's page. So it is refused, here for
        every save path (admin, import) and through :meth:`clean` on the title field of a form.
        Only a change of key is checked, so a run whose key is unchanged always saves, and a run
        with no class yet is not checked: it joins the class holding its key.
        """
        from classes.grouping import grouping_key_for

        key = grouping_key_for(self.title, self.category_id)
        if self.class_record_id is None or not key or key == stored_key:
            return
        other = ClassRecord.objects.filter(runs__grouping_key=key).exclude(pk=self.class_record_id).first()
        if other is not None:
            raise ValidationError({"title": TITLE_TAKEN_MESSAGE.format(title=other.title)})

    def _join_class_record(self, save_kwargs: dict[str, Any]) -> None:
        """File a run with no class under one before it saves, and save the column even on a narrow save."""
        if self.class_record_id is not None:
            return
        self._joined_a_class = True
        self.class_record_id = self._class_record_id_to_join()
        if save_kwargs.get("update_fields") is not None:
            save_kwargs["update_fields"] = [*save_kwargs["update_fields"], "class_record"]

    def _class_record_id_to_join(self) -> int:
        """The class a run with no class joins (#1260): its siblings' class, else a new one.

        A sibling is a run with the same ``grouping_key``, which is how Run it again, splitting
        dates and the catalog card already tell one class's runs apart. A run the release before
        #1260 saved during a deploy has no class either; its next save files it here.
        """
        if self.grouping_key:
            sibling_class_id = (
                type(self)
                ._default_manager.filter(grouping_key=self.grouping_key, class_record__isnull=False)
                .order_by("pk")
                .values_list("class_record_id", flat=True)
                .first()
            )
            if sibling_class_id is not None:
                return sibling_class_id
        return ClassRecord.create_for(self).pk

    # ── Instructors (#686) ───────────────────────────────────────────────────────────

    def teaches(self, member: "Member") -> bool:
        """True when ``member`` is one of this class's instructors."""
        return self.instructor_rows.filter(member=member).exists()

    def registration_ids_with_sent_share(self) -> frozenset[int]:
        """Ids of this class's registrations whose instructor share was already sent and not all taken back (#1613)."""
        from billing.payouts import registration_ids_with_sent_share

        return registration_ids_with_sent_share(self)

    @property
    def instructor_list(self) -> list["Member"]:
        """Every instructor in the order added, in one query.

        The rows' manager joins the member, so a queryset that prefetched ``instructor_rows``
        answers this from the cache: a catalog of cards costs one rows query, not one per card.
        A class not yet saved has no rows; it answers with :attr:`pending_instructors` (the
        composer names the author on a new class this way), or nobody.
        """
        if self.pk is None:
            return list(self.pending_instructors)
        return [row.member for row in self.instructor_rows.all()]

    @property
    def instructor_names(self) -> str:
        """Every instructor's name as one line, in the order added: "A", "A and B", "A, B and C".

        The plain text twin of ``classes/public/_instructor_names.html``, for emails, Discord, the
        flyer and every hub line that names who teaches; empty when nobody is listed.
        """
        return _and_list([member.display_name for member in self.instructor_list])

    @property
    def public_instructor_names(self) -> str:
        """:attr:`instructor_names` for signed out pages and registrant emails: each instructor's
        :attr:`Member.public_name`, never a legal name behind a preferred one."""
        return _and_list([member.public_name for member in self.instructor_list])

    @property
    def staff_instructor_names(self) -> str:
        """:attr:`instructor_names` for staff screens and emails: each instructor's :attr:`Member.staff_label`."""
        return _and_list([member.staff_label for member in self.instructor_list])

    def set_instructors(self, members: Sequence["Member"]) -> None:
        """Make ``members``, in that order, the class's instructors, and move the payee with them.

        A member already listed keeps their row and so their place; the rest leave; new ones are
        appended one at a time so ``added_at`` keeps the order given. The class must be saved.

        Raises:
            ValueError: When ``members`` is empty. A class always has at least one instructor.
        """
        if not members:
            raise ValueError("A class needs at least one instructor.")
        wanted: list[int] = []
        for member in members:
            if member.pk not in wanted:
                wanted.append(member.pk)
        existing = set(self.instructor_rows.values_list("member_id", flat=True))
        self.instructor_rows.exclude(member_id__in=wanted).delete()
        for pk in wanted:
            if pk not in existing:
                ClassInstructor.objects.create(class_offering=self, member_id=pk)
        self._sync_payee()

    def _sync_payee(self) -> None:
        """Keep the ``instructor`` column equal to the first listed instructor, on every save.

        The rows are the only source of truth and nothing reads the column any more (#780). It is
        still written so the release serving during a deploy reads the right payee, until a later
        release drops it. A class with no rows leaves it as it is: whoever makes a class lists its
        instructors with :meth:`set_instructors`. The write bypasses :meth:`save`, so this cannot
        recurse; comparing with the value in memory only spares a needless write.
        """
        first = self.instructor_rows.order_by("added_at", "pk").values_list("member_id", flat=True).first()
        if first is None:
            return
        if first != self.instructor_id:
            type(self)._default_manager.filter(pk=self.pk).update(instructor_id=first)
            self.instructor_id = first

    def suggest_guild_category(self, categories_by_name: dict[str, "Category"] | None = None) -> "Category | None":
        """Suggest a guild-linked category from keywords in the title + description.

        First matching entry in GUILD_CATEGORY_KEYWORDS wins (ordered most→least
        specific so e.g. "Stained Glass" hits Glass before anything else). Returns
        None when nothing matches or the named category doesn't exist. Pass
        categories_by_name (name → guild-linked Category) to avoid a query per call
        when scanning many offerings.
        """
        if categories_by_name is None:
            categories_by_name = {c.name: c for c in Category.objects.filter(guild__isnull=False)}
        haystack = f"{self.title} {self.description}"
        for name, pattern in _COMPILED_GUILD_CATEGORY_KEYWORDS:
            if pattern.search(haystack):
                category = categories_by_name.get(name)
                if category is not None:
                    return category
        return None

    @property
    def required_review_roles(self) -> list[str]:
        """The one reviewer role whose approval publishes this offering (#1183).

        Guild Lead when the class's category is linked to a guild that has a lead set;
        Admin otherwise, so a class never waits on a role with no human attached. One
        review per class: the guild lead's approval publishes a guilded class, and admins
        review only classes with no guild lead. An admin may still approve any pending
        class early (:meth:`approve`); that is not a second gate.
        """
        if (
            self.category_id
            and self.category.guild_id
            and self.category.guild is not None
            and self.category.guild.guild_lead_id
        ):
            return [ClassApproval.Role.GUILD_LEAD]
        return [ClassApproval.Role.ADMIN]

    @property
    def is_guildless(self) -> bool:
        """Whether this class is filed under no guild: General, Workshop, No Guild Affiliation (#1804)."""
        return not (self.category_id and self.category.guild_id)

    @staticmethod
    def guilds_taking_classes() -> "models.QuerySet[Guild]":
        """The guilds a guildless class can be taken into (#1804).

        A guild with a lead, so the gate a refile opens has someone behind it, and a category
        to file the class under (every guild has exactly one).
        """
        from membership.models import Guild

        return Guild.objects.filter(guild_lead__isnull=False, categories__isnull=False).distinct()

    @staticmethod
    def guilds_reviewed_by(member: "Member") -> "models.QuerySet[Guild]":
        """The guilds ``member`` may take a guildless class into, name ordered (#1804).

        Those of :meth:`guilds_taking_classes` they lead or are a Class Reviewer of
        (:attr:`Member.class_reviewed_guilds`).
        """
        return member.class_reviewed_guilds.filter(pk__in=ClassOffering.guilds_taking_classes().values("pk")).order_by(
            "name"
        )

    @staticmethod
    def guildless_reviewer_user_ids() -> set[int]:
        """The logins of everyone who may take a guildless class into a guild: who its review request reaches (#1804).

        The lead and the staff marked Class Reviewer of every guild in
        :meth:`guilds_taking_classes`, in one query.
        """
        from membership.models import Member

        guilds = ClassOffering.guilds_taking_classes().values("pk")
        return set(
            Member.objects.filter(
                Q(led_guilds__in=guilds)
                | Q(guild_staff_roles__guild__in=guilds, guild_staff_roles__can_review_classes=True),
                user__isnull=False,
            ).values_list("user_id", flat=True)
        )

    @property
    def schedule_fingerprint(self) -> str:
        """A digest of this class's session schedule: the thing a guild lead signs off on.

        ``sha256`` over every session's start and end, normalised to UTC and sorted, so the
        same set of dates always hashes the same whatever order the rows come back in.
        Reordering ``sort_order`` alone is therefore not a schedule change; adding, removing
        or retiming a session is.

        A class with no sessions still gets a real digest (the hash of the empty set), never
        the empty string, which on a stored row means "this row predates the field".

        A flexible class's schedule is its date window, so that goes into the digest first.
        A fixed class digests only its sessions, as it always has.

        Since #1183 a guild lead's approval publishes the class, so the digest is a record
        of what the lead signed off on (``ClassApproval.approved_schedule_fingerprint``),
        no longer a way to skip asking them again.
        """
        digest = hashlib.sha256()
        if self.is_flexible:
            digest.update(f"window|{self.flexible_starts_on}|{self.flexible_ends_on}\n".encode())
        stamps = sorted(
            (session.starts_at.astimezone(UTC).isoformat(), session.ends_at.astimezone(UTC).isoformat())
            for session in self.sessions.all()
        )
        for starts_at, ends_at in stamps:
            digest.update(f"{starts_at}|{ends_at}\n".encode())
        return digest.hexdigest()

    def submit_for_review(self, actor: "User | None" = None) -> list["ClassApproval"]:
        """Move from DRAFT to PENDING and open the class's one review gate (#1183).

        The gate is the Guild Lead when the class's category links a guild with a lead,
        otherwise the Admin (:attr:`required_review_roles`). Whoever holds the gate
        publishes the class by approving it (see ``on_review_decision_recorded``); there is
        no second review. An admin can still step in early on a guilded class: their
        approval publishes it too and closes the open guild-lead gate.

        Notifies the reviewer (in-app + email) directly from the model so every submit
        path — quick-submit, create, and edit — fans out the same way. Returns the freshly
        created approval row(s) so callers can introspect the result.

        Args:
            actor: Who submitted, recorded on the activity row so the activity log names them.

        Raises:
            LifecycleRefused: The class is not a draft.
            ClassNotReadyError: The readiness checklist has items still owed.
            RoomTakenError: Something closes its Location on one of its dates (#1952).
        """
        if self.status != self.Status.DRAFT:
            raise LifecycleRefused(f"Only draft classes can be submitted; got {self.status}.")
        items = self.readiness()
        if not all(item.ok for item in items):
            raise ClassNotReadyError(items, "submit")
        self.ensure_room_free()
        self.status = self.Status.PENDING
        self.save(update_fields=["status", "updated_at"])
        # A resubmission is the same class coming back, not a new one. Two kinds of row
        # must not survive it: an undecided gate from the last round (nobody is waiting on
        # that any more) and the bounce that sent the class back — ``_is_bounced``, the
        # ``bounced`` annotation, ``lifecycle`` and ``latest_bounce_row`` all read a bounce
        # row as "changes requested", so a spent one would leave a class that is plainly in
        # review reading as bounced everywhere. APPROVED rows stay as history.
        self.approvals.filter(Q(decision="") | Q(decision__in=_BOUNCE_DECISIONS)).delete()
        row = self._open_review_gate()
        from classes import activity

        activity.log(
            CmsActivity.Kind.CLASS_SUBMITTED,
            class_offering=self,
            actor=actor,
            payload={"required_roles": list(self.required_review_roles), "first_stage": row.role},
        )
        self._notify_reviewer(row)
        return [row]

    def ensure_room_free(self) -> None:
        """Raise ``RoomTakenError`` when something closes this class's Location on one of its saved dates (#1952)."""
        from classes import rooms

        rooms.ensure_room_free(self)

    def lock_room(self) -> None:
        """Lock the class's Location, before its own row, so nobody takes it while this one goes live (#1952)."""
        from membership.services.room_clashes import lock_floor

        lock_floor(self.area_id)

    def _repoint_open_guild_lead_gate(self) -> None:
        """Re-ask the right guild when a class under review is re-filed under another one.

        A gate is an invitation to one guild's lead, and the emailed link is how they
        accept it. Re-filing a PENDING class hands that invitation to a guild that was
        never sent it: :meth:`ClassOfferingQuerySet.awaiting_guild_lead` scopes by the
        class's *current* guild, so the new guild's staff pick the class up and are handed
        the old guild's token. Whichever way the guild is stamped, one of the two parties
        ends up misrepresented, so the fix is not to stamp it more cleverly but to stop the
        invitation outliving the question. The stale gate is closed and a fresh one opened
        for the guild the class now sits in, whose lead is told.

        Deliberately silent in three cases. A class that is not PENDING has no gate anyone
        is waiting on. A move inside one guild (Forge Basics to Forge Advanced) does not
        change who was asked. And a gate already decided is history, not an invitation: the
        approval a guild gave stands on its own row and is read back through
        :meth:`_guild_lead_row_speaks_here`.

        The invariant it restores, in one line: a class under review holds an open guild
        lead gate for the guild it is filed under exactly when it needs one. Both halves
        matter. A class carried *out* of a guild leaves a gate behind that the new guild's
        staff would be handed; a class carried *into* one, by the admin guild tagging
        screen, arrives needing a gate it has never had, and without this would sit with
        its guild step permanently unreached while an admin publishes it unasked.

        Reopening runs the gate choice again rather than assuming a guild lead is wanted,
        so a class re-filed under a guildless category resumes at the Admin gate exactly as
        a fresh submission would, and does not mint a second admin gate when one is already
        open. A class carried into a guild while its admin gate is open gets a guild lead
        gate beside it; whichever reviewer approves first publishes it and closes the other.

        The notification goes out on commit, so a save rolled back never leaves a live link
        pointing at a row that never existed: an edit that takes a Location (#1952) saves inside
        a transaction.
        """
        if self.status != self.Status.PENDING:
            return
        guild_id = self.category.guild_id
        open_gates = list(self.approvals.filter(role=ClassApproval.Role.GUILD_LEAD, decision=""))
        wanted = ClassApproval.Role.GUILD_LEAD in self.required_review_roles
        speaks_here = [gate for gate in open_gates if gate.opened_for_guild_id == guild_id]
        if open_gates == speaks_here and bool(speaks_here) == wanted:
            return
        self.approvals.filter(role=ClassApproval.Role.GUILD_LEAD, decision="").delete()
        if not wanted and self.approvals.filter(role=ClassApproval.Role.ADMIN, decision="").exists():
            return
        gate = self._open_review_gate()
        transaction.on_commit(lambda: self._notify_reviewer(gate))

    def _open_review_gate(self) -> "ClassApproval":
        """Create the single approval row that opens this class's review.

        Guild Lead when the category's guild has a lead, Admin otherwise
        (:attr:`required_review_roles`). A guilded class always goes to its guild: the lead's
        sign off is also the check on shop time, so an earlier approval of the same dates
        does not hand the class to an admin instead (#1183).
        """
        return ClassApproval.objects.create(class_offering=self, role=self.required_review_roles[0])

    def _notify_reviewer(self, row: "ClassApproval") -> None:
        """Fan out the reviewer's notification + email for a freshly opened gate.

        The guild-lead branch routes through :func:`classes.emails.send_guild_lead_review_request`
        and the admin branch through :func:`classes.emails.send_admin_review_request`. Each now
        fires a single ``class_review_requested`` event that owns BOTH the dedicated
        ``review_request`` email and (for the guild-lead branch) the in-app row to the guild's
        leadership — so opted-in leadership receive exactly one email and one bell row, never the
        old dispatch + dedicated-send pair. The admin branch stays email-only, as today.
        """
        from classes import emails

        if row.role == ClassApproval.Role.GUILD_LEAD:
            emails.send_guild_lead_review_request(self, row)
        else:
            emails.send_admin_review_request(self, row)

    def approve(self, admin_user) -> "ClassApproval":
        """Record an admin approval via the ClassApproval pathway.

        Maintained for callers (views, tests) that already used this name.
        Creates a fresh ADMIN approval row if one doesn't exist for the
        current cycle and decides it APPROVED on the admin's behalf. Returns
        the decided row so callers can email the instructor the outcome.
        """
        if self.status != self.Status.PENDING:
            raise LifecycleRefused(f"Only pending classes can be approved; got {self.status}.")
        if not self.is_ready:
            # Refuse BEFORE minting the admin row, so an unready class never strands an
            # open ADMIN row beside the guild lead's gate.
            from django.core.exceptions import ValidationError

            raise ValidationError(self.readiness_error("publish"))
        # One transaction with the decision: if another approval already published the class,
        # the admin row minted here goes with the no-op instead of standing open on a live class.
        with transaction.atomic():
            self.lock_room()
            row = self.approvals.filter(
                role=ClassApproval.Role.ADMIN, decision=""
            ).first() or ClassApproval.objects.create(class_offering=self, role=ClassApproval.Role.ADMIN)
            # Pin the offering instance so the lifecycle hook (which may publish)
            # mutates *this* object's status. The filter path would otherwise load
            # a separate ClassOffering instance, leaving self.status stale.
            row.class_offering = self
            if not row.decide(ClassApproval.Decision.APPROVED, user=admin_user):
                raise LifecycleRefused("This class was already decided by another reviewer.")
        return row

    def record_review_decision(
        self,
        decision: str,
        *,
        role: str,
        approval: "ClassApproval | None",
        user: "User | None",
        notes: str,
    ) -> "ClassApproval | None":
        """Record a review page decision on ``approval``, or on a ``role`` row minted for it.

        The review page passes no row when an admin decides a class whose open gate is someone
        else's. That row is minted here, in the decision's transaction (#1183), so a refused or
        lost decision leaves no open admin row behind. Returns the decided row, or None when
        another reviewer decided the class first and nothing was recorded. A refusal (an unready
        class, a lead gate that no longer speaks for this class) raises ``ValidationError``.
        """
        if approval is not None:
            approval.refuse_guildless_decision(decision, user)
        with transaction.atomic():
            self.lock_room()
            if approval is None:
                approval = ClassApproval.objects.create(class_offering=self, role=role)
            if not approval.decide(decision, user=user, notes=notes):
                transaction.set_rollback(True)
                return None
        return approval

    def guild_move_options(self, user: "AbstractBaseUser | AnonymousUser | None") -> "GuildMoveOptions | None":
        """Where ``user`` may move this class from its review page, or None when they may not (#1804).

        Only a pending class moves. An admin, a superuser or a Class Approver may move any of
        them into any guild that can take a class (:meth:`guilds_taking_classes`) or out to no
        guild. A guild lead or Class Reviewer may move a class with no guild into one of the
        guilds they review (:meth:`guilds_reviewed_by`). Nobody else, and nobody signed out.
        """
        if self.status != self.Status.PENDING or user is None or not user.is_authenticated:
            return None
        from membership.models import Member

        member = Member.objects.filter(user_id=user.pk).first()
        if getattr(user, "is_superuser", False) or (member is not None and ClassApproval._is_class_admin(member)):
            return GuildMoveOptions(guilds=list(self.guilds_taking_classes().order_by("name")), allows_no_guild=True)
        if member is None or not self.is_guildless:
            return None
        guilds = list(self.guilds_reviewed_by(member))
        return GuildMoveOptions(guilds=guilds, allows_no_guild=False) if guilds else None

    def move_to_guild(self, guild: "Guild | None", *, user: "User") -> "ClassApproval":
        """Refile this pending class under ``guild``'s category, or with no guild, from its review page (#1804).

        The move is a normal category save, so :meth:`_repoint_open_guild_lead_gate` opens the
        new guild's gate and asks its lead, or reopens the Admin gate for a class moved out of
        its guild. A class with no guild moved into one also loses its open Admin gate: that
        link went to every guild's reviewers and must not decide a class that now has a guild.
        Moving a class where it already is changes nothing. The class is locked first, so of
        two reviewers moving it at once the second is told it already moved.

        Returns:
            The class's open review gate after the move.

        Raises:
            ValidationError: The class is no longer pending, another reviewer already moved it,
                ``user`` may not move it there, or there is no General class type to move it to.
        """
        with transaction.atomic():
            ClassOffering.objects.select_for_update().filter(pk=self.pk).values_list("pk", flat=True).first()
            self.refresh_from_db(fields=["status", "category"])
            if self.status != self.Status.PENDING:
                raise ValidationError("This class is no longer awaiting review.")
            options = self.guild_move_options(user)
            if options is None:
                if not self.is_guildless:
                    raise ValidationError(f"Another reviewer already moved this class into {self.category.guild}.")
                raise ValidationError("Only guild leads, Class Reviewers and admins can move this class.")
            if guild is None:
                if not options.allows_no_guild:
                    raise ValidationError("Only admins and Class Approvers can take a class out of its guild.")
                category = (
                    self.category
                    if self.is_guildless
                    else Category.objects.filter(guild__isnull=True, name="General").first()
                )
                if category is None:
                    raise ValidationError("There is no General class type to move this class to.")
            else:
                if guild.pk not in {option.pk for option in options.guilds}:
                    raise ValidationError(f"You cannot move this class into {guild.name}.")
                # guilds_taking_classes() admits only guilds with a category, so there is always one.
                category = guild.categories.order_by("pk")[0]
            was_guildless = self.is_guildless
            if category.guild_id != self.category.guild_id:
                self.category = category
                self.save(update_fields=["category", "updated_at"])
            if was_guildless and guild is not None:
                stale = self.approvals.filter(role=ClassApproval.Role.ADMIN, decision="")
                ClassApproval.mark_review_bells_read(list(stale.values_list("token", flat=True)))
                stale.delete()
        # A pending class always holds an open gate: the move keeps or reopens one.
        return self.approvals.filter(decision="").latest("created_at")

    def publish(self, actor: "User | None", *, by_approval: bool = False) -> None:
        """The single place a class goes live: stamps the row and logs it.

        Called by the reviewer's approval (``on_review_decision_recorded``: the guild lead's,
        or an admin's) and by the admin's direct create path. Refuses an unready class (no photos, no dates,
        no real description, no capacity) so the catalog never shows a class nobody can
        book.

        A single class carrying several dates is split in the same transaction: it keeps its
        earliest date and each later one goes live as its own run (:meth:`split_dates_into_runs`).

        A class opted into Eventbrite is listed there by a task queued on commit, never in the
        request: a first listing uploads the whole gallery, which outlasted the web worker's timeout.

        Publishing notifies nobody site-wide. The instructor's "Your class was approved"
        bell row + the rich "live!" email fan out from the ``instructor_class_approved``
        event emitted by ``classes.emails.send_class_review_decision`` (called by the view
        right after the publishing decision), and members hear that a new class is live
        from the ``announce_new_classes`` cron, which posts every newly bookable offering
        to #classes every 15 minutes.

        Republishing announces nothing. The cron stamps :attr:`channel_announced_at` once
        and :meth:`unpublish` never clears it, so a class taken back to draft and published
        again is not news a second time. The retired ``class_published`` event used to make
        it news again, by carrying the publish moment in its ledger key; that is gone
        deliberately, not by oversight.

        Args:
            actor: Who published: the approver, or the admin publishing directly.
            by_approval: The approval's own row already tells the activity log on Discord, so
                this publish row stays off it: one line per approval, not two.

        Raises:
            ClassNotReadyError: When :attr:`is_ready` is False, naming every failing item.
            RoomTakenError: Something closes its Location on one of its dates (#1952).
        """
        items = self.readiness()
        if not all(item.ok for item in items):
            raise ClassNotReadyError(items, "publish")
        # One transaction: a split that fails leaves the class unsplit and unpublished (#823).
        with transaction.atomic():
            self.lock_room()
            self.ensure_room_free()
            self._stamp_published(actor, off_activity_log=by_approval)
            self.split_dates_into_runs(actor)
        self._queue_eventbrite_listing()

    def _queue_eventbrite_listing(self) -> None:
        """Send this class to Eventbrite from the task queue once the publish commits, never in the request.

        A first listing uploads the whole gallery to Eventbrite, which outlasted the web worker's
        timeout and took the approval down with it. A class never opted in and never listed
        queues nothing.
        """
        if not self.eventbrite_enabled and not self.eventbrite_event_id:
            return
        from classes.tasks import sync_published_class_to_eventbrite
        from core.tasks import enqueue_on_commit

        enqueue_on_commit(sync_published_class_to_eventbrite, self.pk)

    def _stamp_published(
        self, actor: "User | None", *, also_save: Sequence[str] = (), off_activity_log: bool = False
    ) -> None:
        """Mark this row live: the status, ``published_at`` and ``approved_by`` columns, the log, the instructor page.

        Everything :meth:`publish` writes once readiness has passed, shared with the runs
        :meth:`split_dates_into_runs` makes, which go live without a readiness check of their own.

        Args:
            actor: Who published, stamped as ``approved_by`` and on the activity row.
            also_save: Further columns the caller set in memory, written in the same save.
            off_activity_log: Keep the publish row off the activity log on Discord (it stays in
                the feed): an approval already posted it, or this is a run split from a class
                whose own publish posts.
        """
        from classes import activity
        from core.activity_log import OFF_LOG_KEY

        self.status = self.Status.PUBLISHED
        self.approved_by = actor
        self.published_at = timezone.now()
        self.save(update_fields=["status", "approved_by", "published_at", "updated_at", *also_save])
        activity.log(
            CmsActivity.Kind.CLASS_PUBLISHED,
            class_offering=self,
            actor=actor,
            payload={OFF_LOG_KEY: True} if off_activity_log else None,
        )
        # The public instructor page goes live with the first published class, for every
        # listed instructor (#686), but only while the member still holds teaching access: a
        # revoked instructor whose class an admin publishes never gets a page re-minted behind
        # an admin's back. A page minted here completes the Instructor permission, so it writes
        # its Granted row (#1361), naming whoever published.
        for member in self.instructor_list:
            if member.can_create_classes and member.ensure_instructor_slug():
                member.log_instructor_page_published(actor)

    def cancel(self, actor: "User | None", reason: str, *, refund_paid: bool = False, share_decision: str = "") -> None:
        """Cancel a live class: the member-facing event. Everyone registered is told why.

        Distinct from :meth:`archive` (quiet housekeeping). Sets the three cancel columns,
        logs ``CLASS_CANCELLED``, and emits ``class_cancelled``: an in-app broadcast to all
        active members (as before) and the cancellation EMAIL, carrying ``reason``, to the
        people who actually booked, including guests with no account. With ``refund_paid``
        (the Cancel class box's Refund all, #1613) every paid site signup gets a full refund
        queued with ``share_decision``, through :meth:`_queue_cancel_refunds`; otherwise refunds
        stay a staff action through the per-registration refund panel.

        Raises:
            ValueError: If the class is not PUBLISHED, has already finished, or ``reason``
                is blank.
        """
        if self.status != self.Status.PUBLISHED:
            raise LifecycleRefused(f"Only published classes can be cancelled; got {self.status}.")
        if self.lifecycle == self.Lifecycle.COMPLETED:
            # Still PUBLISHED, but every session has ended: cancelling would email people
            # about a class they already took. Guard here so the admin path is covered too.
            raise LifecycleRefused("This class has already happened.")
        reason = reason.strip()
        if not reason:
            raise LifecycleRefused("A cancellation reason is required.")
        from classes import activity
        from core.events.emit import emit

        self.status = self.Status.CANCELLED
        self.cancelled_at = timezone.now()
        self.cancelled_by = getattr(actor, "member", None) if actor is not None else None
        self.cancellation_reason = reason
        self.save(
            update_fields=["status", "cancelled_at", "cancelled_by", "cancellation_reason", "updated_at"],
        )
        activity.log(
            CmsActivity.Kind.CLASS_CANCELLED,
            class_offering=self,
            actor=actor,
            payload={"reason": reason},
        )
        # ``suppress_email=True`` is unconditional (not merely implied by a non-empty
        # ``email_to``) so cancelling a class nobody booked can never turn into a
        # site-wide email blast to every active member.
        emit(
            "class_cancelled",
            actor=actor,
            target=self,
            context=self.cancellation_notice_context(),
            url="/classes/",
            email_to=self.registrant_notice_emails,
            suppress_email=True,
            period=f"offering:{self.pk}:cancelled",
        )
        if refund_paid:
            self._queue_cancel_refunds(actor, share_decision)
        else:
            self._notify_refund_authority_if_instructor_cancelled(actor)
        self.sync_eventbrite_listing()
        self._queue_mailchimp_tag_syncs()

    def _queue_mailchimp_tag_syncs(self) -> None:
        """A cancelled class stops counting as a booking, so each confirmed registrant's series tags change (#1396)."""
        from core.mailchimp_tags import queue_tag_sync

        emails = self.registrations.filter(status=Registration.Status.CONFIRMED).values_list("email", flat=True)
        for email in sorted({email.lower() for email in emails}):
            queue_tag_sync(email)

    def cancellation_notice_context(self) -> dict[str, str]:
        """The ``class_cancelled`` email's context for this cancelled class, its saved reason included."""
        return {
            "member_name": "there",
            "class_title": self.title,
            "class_starts_at": self.cancellation_date_label,
            "classes_url": f"{settings.BOOK_BASE_URL}/classes/",
            "reason": self.cancellation_reason,
        }

    def send_cancellation_notice(self, registration: "Registration") -> None:
        """Email one registrant the standard ``class_cancelled`` notice, and nobody else (#1182).

        For a payment that landed after the class was cancelled: that person missed the notice
        everyone else got. Email only, to their address: no bell row, no push and no broadcast,
        which went out once with the cancel.
        """
        from core.events.emit import emit

        emit(
            "class_cancelled",
            target=self,
            context=self.cancellation_notice_context(),
            url="/classes/",
            email_to=registration.email,
            recipient_user_ids=set(),
            suppress_email=True,
            suppress_broadcast=True,
            period=f"offering:{self.pk}:cancelled:reg:{registration.pk}",
        )

    def cancel_for_minimum(self, now: datetime) -> bool:
        """Cancel this class for too few signups and queue a full refund for every paid signup (#1182).

        Runs under a lock on the class row and re-checks :meth:`ClassOfferingQuerySet.due_minimum_cancel`
        inside it, so two runs of the sweep cancel a class once. The cancel is :meth:`cancel`
        with no actor: the standard cancellation email to everyone booked, and no instructor's
        refund notice. Each paid signup made on this site gets its own durable refund task,
        queued inside the same transaction as the cancel (:func:`core.tasks.enqueue_in_transaction`),
        so the cancel and its refunds persist together or not at all, and one Stripe refusal
        never strands the rest. A paid seat it cannot refund itself (an Eventbrite ticket, or a
        paid row with no Stripe payment on file) is left to the refunders, who get the
        ``class_cancelled_admin_notice`` naming how many.

        Returns:
            True when this call cancelled the class, False when it was no longer due.
        """
        from classes.tasks import refund_cancelled_class_payment
        from core.tasks import enqueue_in_transaction

        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            if not type(self).objects.due_minimum_cancel(now).filter(pk=locked.pk).exists():
                return False
            locked.cancel(actor=None, reason=MINIMUM_SIGNUPS_CANCEL_REASON)
            refundable, left_for_refunders = locked.paid_seat_refunds()
            if left_for_refunders:
                locked._notify_refund_authority(
                    actor=None, cancelled_by=MINIMUM_SIGNUPS_CANCELLED_BY, paid_count=left_for_refunders
                )
            for registration_pk in refundable:
                enqueue_in_transaction(refund_cancelled_class_payment, registration_pk)
        self.refresh_from_db()
        return True

    def paid_seat_refunds(self) -> tuple[list[int], int]:
        """The paid signups a cancel refunds by itself, and how many paid ones it leaves to the refunders.

        Refundable here: a site signup that took a card or credit payment. Left: an Eventbrite
        ticket, a paid row with no payment on file, and any money paid by hand, which is never
        refunded automatically (#1182). Shared by :meth:`cancel_for_minimum` and Refund all (#1613).
        """
        paid = self.registrations.filter(
            status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES,
            amount_paid_cents__gt=0,
        )
        refundable = list(paid.filter(TOOK_PAYMENT, source=RegistrationSource.SITE).values_list("pk", flat=True))
        left = paid.exclude(TOOK_PAYMENT & Q(hand_paid_cents=0, source=RegistrationSource.SITE)).count()
        return refundable, left

    @property
    def refund_all_cents(self) -> int:
        """What Refund all would send back: every refundable paid signup's remainder, for the Cancel class box (#1613)."""
        refundable, _left = self.paid_seat_refunds()
        registrations = Registration.objects.filter(pk__in=refundable).prefetch_related("refunds")
        return sum(registration.refundable_here_cents for registration in registrations)

    def _queue_cancel_refunds(self, actor: "User | None", share_decision: str) -> None:
        """Refund all on a cancel (#1613): queue a full refund per paid site signup, tell the refunders about the rest.

        The refunders hear only about what is left (an Eventbrite ticket, money paid by hand),
        and only when the class's instructor cancelled, as without Refund all; an admin is
        already on the page.
        """
        from classes.tasks import refund_cancelled_class_payment
        from core.tasks import enqueue_in_transaction

        with transaction.atomic():
            refundable, left = self.paid_seat_refunds()
            actor_member = getattr(actor, "member", None) if actor is not None else None
            if left and actor_member is not None and self.teaches(actor_member):
                self._notify_refund_authority(actor=actor, cancelled_by=actor_member.staff_label, paid_count=left)
            for registration_pk in refundable:
                enqueue_in_transaction(refund_cancelled_class_payment, registration_pk, share_decision)

    def _notify_refund_authority_if_instructor_cancelled(self, actor: "User | None") -> None:
        """When the instructor cancelled their own class and money was paid, tell the refunders.

        Refunds stay a staff action through the per-registration refund panel; this is the
        in-app + email notice naming the count, to fog admins OR REFUNDS holders. An admin's
        own cancel raises nothing (they are already on the page), and a free class needs no
        refund.
        """
        actor_member = getattr(actor, "member", None) if actor is not None else None
        if actor_member is None or not self.teaches(actor_member):
            return
        paid = self.paid_registration_count
        if not paid:
            return
        self._notify_refund_authority(actor=actor, cancelled_by=actor_member.staff_label, paid_count=paid)

    def _notify_refund_authority(self, *, actor: "User | None", cancelled_by: str, paid_count: int) -> None:
        """The ``class_cancelled_admin_notice`` to fog admins and REFUNDS holders: N paid signups need refunds.

        ``cancelled_by`` fills the copy's ``instructor_name``: the instructor's name, or what
        cancelled the class when no person did (#1182).
        """
        from django.urls import reverse

        from classes.emails import _absolute_url
        from core.events.emit import emit

        # The LEGACY name on purpose, and it must stay that way. This URL is stamped into a
        # persisted ``Notification.url`` / ``EventDelivery.url`` CharField at creation and into
        # an email nobody can recall, so it outlives the deploy that wrote it. Reversed to the
        # merged name, every notice minted while this change is live would carry
        # /classes/teach/classes/<pk>/… — and after a revert that path is instructor-scoped, so
        # the admin it was addressed to taps it out of the push tray and gets the marketing
        # page or a 404. The legacy name costs one 302 hop while live and resolves natively
        # after a revert.
        registrations_path = reverse("classes:admin_class_registrations", kwargs={"pk": self.pk})
        emit(
            "class_cancelled_admin_notice",
            actor=actor,
            target=self,
            context={
                "instructor_name": cancelled_by,
                "class_title": self.title,
                "paid_count": str(paid_count),
                "registrations_url": _absolute_url(registrations_path),
            },
            url=registrations_path,
            period=f"offering:{self.pk}:cancelled:refunds",
        )

    def withdraw_submission(self, actor: "User | None" = None) -> None:
        """Take back a PENDING submission: back to DRAFT, reviewers stop seeing it.

        Every approval row is deleted, including an APPROVED guild-lead row, so the draft
        reads plain Draft rather than masquerading as a bounce. Submitting again opens a
        fresh review gate as usual. ``actor`` is the instructor's user, threaded into
        the activity row so the feed shows a name rather than "System".

        Raises:
            ValueError: If the class is not PENDING.
        """
        if self.status != self.Status.PENDING:
            raise ValueError(f"Only classes in review can be withdrawn; got {self.status}.")
        from classes import activity

        self.approvals.all().delete()
        self.status = self.Status.DRAFT
        self.save(update_fields=["status", "updated_at"])
        activity.log(CmsActivity.Kind.CLASS_WITHDRAWN, class_offering=self, actor=actor)

    # --- Dates on a live class (#1186) -------------------------------------------------------

    #: What a flexible class with no window reads as in a date list.
    ANY_TIME_LINE: ClassVar[str] = "Any time, arranged with each student"

    @property
    def date_lines(self) -> list[str]:
        """The class's dates as its registrants read them, one line per session, in order (#1186).

        A dated class lists each session in the site's timezone ("Sat, Nov 22, 2026 at 10:00 AM to
        12:00 PM"); a flexible class reads its window, or :attr:`ANY_TIME_LINE` with none. The
        published edit page takes these before a save and :meth:`announce_new_dates` compares them
        after, so "moved, added or removed" is any difference a registrant could read.
        """
        if self.is_flexible:
            return [self.flexible_window_label or self.ANY_TIME_LINE]
        return [
            f"{date_format(localtime(s.starts_at), 'D, M j, Y')} at {date_format(localtime(s.starts_at), 'g:i A')}"
            f" to {date_format(localtime(s.ends_at), 'g:i A')}"
            for s in self.sessions.order_by("starts_at")
        ]

    def announce_new_dates(self, before: list[str], actor: "User | None") -> bool:
        """Tell the registrants and the guild lead that this live class has new dates (#1186).

        Compares ``before`` (:attr:`date_lines` read before the save) with the dates now saved.
        Nothing differs: nothing is sent. Otherwise one durable task is queued once the save
        commits (:func:`classes.tasks.send_new_dates_notices`): one email to each seat holder and
        one notice to the guild lead, the CMS Administrators for a class with no lead. The class
        stays live and needs no new review. The token makes this change its own dedupe period, so
        the task run twice sends nothing more, while a later change back is told again.

        A change stamps :attr:`dates_changed_at`, which lets everyone signed up before it cancel for
        a full refund (#1740). It is written with a queryset update so no save side effect reruns.

        Returns:
            True when the dates changed and the notices were queued.
        """
        after = self.date_lines
        if after == before:
            return False
        self.dates_changed_at = timezone.now()
        ClassOffering.objects.filter(pk=self.pk).update(dates_changed_at=self.dates_changed_at)
        from uuid import uuid4

        from classes.tasks import send_new_dates_notices
        from core.tasks import enqueue_on_commit

        actor_id = actor.pk if actor is not None else None
        enqueue_on_commit(send_new_dates_notices, self.pk, before, after, actor_id, uuid4().hex[:12])
        return True

    @property
    def new_dates_guild(self) -> Guild | None:
        """The guild whose lead hears that the dates moved, or ``None`` for the CMS Administrators (#1186)."""
        guild = self.category.guild if self.category_id else None
        if guild is None or guild.guild_lead_id is None:
            return None
        return guild

    #: Why an instructor cannot take a class with sign ups out of the catalog (#1186).
    TAKE_DOWN_HAS_SIGNUPS: ClassVar[str] = (
        "People are signed up for this class. Use Cancel class instead, which tells them."
    )

    def take_out_of_catalog(self, actor: "User | None") -> None:
        """The instructor's unpublish (#1186): back to draft, but only while nobody holds a seat.

        A class with sign ups comes down through :meth:`cancel`, which tells the people booked;
        :meth:`unpublish` is quiet, so it is the instructor's only while nobody would go untold.

        Raises:
            ValueError: If anyone holds a seat (:attr:`active_registration_count`), or the class
                is not PUBLISHED (from :meth:`unpublish`).
        """
        if self.active_registration_count:
            raise ValueError(self.TAKE_DOWN_HAS_SIGNUPS)
        self.unpublish(actor=actor)

    # --- The class's messages (the shared thread, core.threads) -------------------------------

    #: The two sides of a class's thread, as :meth:`message_side` names them.
    MESSAGE_SIDE_INSTRUCTOR: ClassVar[str] = "instructor"
    MESSAGE_SIDE_REVIEWER: ClassVar[str] = "reviewer"

    @property
    def messages_path(self) -> str:
        """The stable link to this class's messages: it sends each viewer to the page that shows them."""
        from django.urls import reverse

        return reverse("classes:class_messages", kwargs={"pk": self.pk})

    @property
    def message_thread_key(self) -> str:
        """The thread's id on a page (``data-thread-open``) and in ``?messages=`` after a send."""
        return f"class-{self.pk}"

    def thread(self) -> list[ClassMessage]:
        """Every message on this class, oldest first, with its author and photos.

        Each message is handed this instance, so its side is answered from
        :meth:`instructor_user_ids`, cached here: a thread of any length costs a fixed number
        of queries.
        """
        messages = list(self.messages.select_related("author__member").prefetch_related("photos"))
        for message in messages:
            message.class_offering = self
        return messages

    def instructor_user_ids(self) -> set[int]:
        """The accounts of every instructor of this class: whoever writes as one is the instructor side.

        Cached on the instance, because every message on a thread asks it.
        """
        cached: set[int] | None = getattr(self, "_instructor_user_ids_cache", None)
        if cached is None:
            cached = {member.user_id for member in self.instructor_list if member.user_id is not None}
            self._instructor_user_ids_cache = cached
        return cached

    @property
    def message_review_guild(self) -> Guild | None:
        """The guild whose reviewers are this thread's reviewer side, or ``None`` for the CMS Administrators.

        The same guild the first review gate is opened for: a class whose category's guild has a
        lead is reviewed by that guild (its lead and Class Reviewers); any other class by the CMS
        Administrators (:func:`core.events.resolvers.guild_leadership_or_class_approvers`).
        """
        if ClassApproval.Role.GUILD_LEAD in self.required_review_roles:
            return self.category.guild
        return None

    def reviewer_user_ids(self) -> set[int]:
        """Who an instructor's message reaches: the class's reviewers (the review request's audience).

        Never widened with every admin: an admin reads and writes on every thread, and hears
        an instructor's answer only after writing there (:meth:`ClassMessage.reviewer_recipient_ids`).
        """
        from core.events.resolvers import guild_leadership_or_class_approvers

        return {user.pk for user, _reason in guild_leadership_or_class_approvers({"guild": self.message_review_guild})}

    @property
    def reviewers_label(self) -> str:
        """Who the reviewer side is, in words: "the Ceramics Guild lead and Class Reviewers" or "the CMS Administrators"."""
        guild = self.message_review_guild
        if guild is not None:
            return f"the {guild.name} lead and Class Reviewers"
        return "the CMS Administrators"

    def message_side(self, user: AbstractBaseUser | AnonymousUser | None) -> str | None:
        """Which side of this class's thread ``user`` writes on, or ``None`` when it is not theirs.

        An instructor of the class writes as the instructor side, whatever else they are. The
        reviewer side is the class's reviewers (the lead and Class Reviewers of
        :attr:`message_review_guild`, a guild with a lead, so the same people its messages
        reach), the CMS Administrators, and every admin. A guild with no lead does not review
        its classes, so its Class Reviewers have no side on them. A pending class with no guild
        adds everyone who could take it into a guild (:meth:`guilds_reviewed_by`, #1804).
        """
        if user is None or not user.is_authenticated:
            return None
        if user.pk in self.instructor_user_ids():
            return self.MESSAGE_SIDE_INSTRUCTOR
        if getattr(user, "is_superuser", False):
            return self.MESSAGE_SIDE_REVIEWER
        from membership.models import AdminCapability, Member

        member = Member.objects.filter(user_id=user.pk).first()
        if member is None:
            return None
        if member.is_fog_admin or member.has_admin_capability(AdminCapability.Capability.CLASS_APPROVER):
            return self.MESSAGE_SIDE_REVIEWER
        guild = self.message_review_guild
        if guild is not None and guild.reviews_classes(member):
            return self.MESSAGE_SIDE_REVIEWER
        # A pending class with no guild is every guild's to review (#1804), so whoever could
        # take it in may write to its instructors without taking it.
        if self.status == self.Status.PENDING and self.is_guildless and self.guilds_reviewed_by(member).exists():
            return self.MESSAGE_SIDE_REVIEWER
        return None

    def post_message(self, *, author: User | None, body: str, photos: Sequence[Any] = ()) -> ClassMessage:
        """Post a message on this class's thread and tell the other side, every time.

        An instructor writing tells the reviewers (:meth:`reviewer_user_ids`); anyone else
        writing (a reviewer, an admin, a review link used signed out) tells the instructors.
        Either way the author is left out.
        """
        return ClassMessage.post(author=author, body=body, photos=list(photos), class_offering=self)

    def write_message(
        self, *, author: User | None, body: str, created_at: datetime | None = None
    ) -> ClassMessage | None:
        """Save a message that rides on another notice (a decision's note); tells nobody.

        Blank text writes nothing and returns ``None``. ``created_at`` dates it at the action it
        belongs to (a decision is dated when it was decided).
        """
        if not body.strip():
            return None
        return ClassMessage.write(
            author=author, body=body, class_offering=self, created_at=created_at or timezone.now()
        )

    @property
    def archive_blocker(self) -> str:
        """Why :meth:`archive` would refuse right now, or ``""`` when archiving is allowed.

        An upcoming class with active registrations must be cancelled (so registrants
        hear about it), never quietly archived.
        """
        if self.lifecycle != self.Lifecycle.UPCOMING:
            return ""
        active = self.active_registration_count
        if not active:
            return ""
        return f"Cancel this class instead. It has upcoming dates and {active} active registrations."

    def archive(self) -> None:
        """Quiet housekeeping: the class leaves every list and the catalog. Nobody is told.

        Registrations stay on record and :meth:`restore` brings the class back as a draft.

        Raises:
            ValueError: For an upcoming class with active registrations (see
                :attr:`archive_blocker`); cancel it instead.
        """
        blocker = self.archive_blocker
        if blocker:
            raise LifecycleRefused(blocker)
        self.status = self.Status.ARCHIVED
        self.save(update_fields=["status", "updated_at"])
        from classes import activity

        activity.log(CmsActivity.Kind.CLASS_ARCHIVED, class_offering=self)
        self.sync_eventbrite_listing()

    def restore(self) -> None:
        """Bring an archived class back as a draft. It needs review again before it goes live.

        Raises:
            ValueError: If the class is not ARCHIVED.
        """
        if self.status != self.Status.ARCHIVED:
            raise LifecycleRefused(f"Only archived classes can be restored; got {self.status}.")
        from classes import activity

        self.approvals.all().delete()
        self.status = self.Status.DRAFT
        self.cancelled_at = None
        self.cancelled_by = None
        self.cancellation_reason = ""
        self.save(
            update_fields=["status", "cancelled_at", "cancelled_by", "cancellation_reason", "updated_at"],
        )
        activity.log(CmsActivity.Kind.CLASS_RESTORED, class_offering=self)

    def unpublish(self, actor: "User | None" = None) -> None:
        """Take a live class back to draft so it can be reworked and submitted again.

        The exact reverse of :meth:`publish`: status, ``approved_by`` and
        ``published_at`` are unwound together, and every approval row is dropped so
        the class re-enters review from the first gate.

        This is deliberately quiet. Unlike :meth:`cancel` it emits nothing and emails
        nobody: registrations stay exactly as they are, and the people holding them
        keep their spots. The class simply leaves the catalog. Use :meth:`cancel` when
        the class is genuinely not happening and registrants need to hear about it.

        Raises:
            ValueError: If the class is not currently PUBLISHED.
        """
        if self.status != self.Status.PUBLISHED:
            raise LifecycleRefused(f"Only a published class can be taken back to draft; got {self.status}.")
        from classes import activity

        self.approvals.all().delete()
        self.status = self.Status.DRAFT
        self.approved_by = None
        self.published_at = None
        self.save(update_fields=["status", "approved_by", "published_at", "updated_at"])
        activity.log(CmsActivity.Kind.CLASS_UNPUBLISHED, class_offering=self, actor=actor)
        self.sync_eventbrite_listing()

    @property
    def wants_eventbrite_listing(self) -> bool:
        """Whether this class belongs on Eventbrite right now.

        Opted in, fixed (a flexible class has no dates to list), dated, and live in the public
        catalog. ``public()`` keeps private classes off; demo classes (:attr:`is_demo`) are refused
        here too, because ``public()`` lets them through while demo mode is on.
        """
        if not self.eventbrite_enabled or self.is_flexible or self.is_demo:
            return False
        if self.has_price_options:
            return False  # one Eventbrite ticket has one price; every save refuses the pair first (#1842)
        if not self.sessions.exists():
            return False
        return type(self).objects.public().filter(pk=self.pk).exists()

    def end_eventbrite_listing(self) -> bool:
        """End the Eventbrite listing now, before the row is deleted; True when nothing is left selling.

        Synchronous, unlike every other push: once the row is gone there is nothing for
        ``retry_eventbrite_pushes`` to find. False (sync off, or Eventbrite refused) means the
        event may still be selling, and the reason is in :attr:`eventbrite_sync_error`.
        """
        if not self.eventbrite_event_id or self.eventbrite_sync_state == self.EventbriteSyncState.ENDED:
            return True
        self.eventbrite_enabled = False  # in memory only: the sync save writes the sync fields alone
        self.sync_eventbrite_listing()
        return self.eventbrite_sync_state == self.EventbriteSyncState.ENDED

    @property
    def eventbrite_sync_label(self) -> str:
        """The listing's state in a few words for admins, with the recorded reason where there is one."""
        state = self.EventbriteSyncState
        error = self.eventbrite_sync_error
        labels = {
            state.IDLE: "Not on Eventbrite yet",
            state.PENDING: f"Waiting to sync: {error}" if error else "Waiting to sync",
            state.LISTED: f"Listed on Eventbrite. {error}" if error else "Listed on Eventbrite",
            state.ENDED: f"Ended on Eventbrite. {error}" if error else "Ended on Eventbrite",
            state.FAILED: f"Failed: {error}",
        }
        return labels[self.EventbriteSyncState(self.eventbrite_sync_state)]

    @property
    def eventbrite_event_url(self) -> str:
        """The public Eventbrite page while the class is listed there, else ``""``."""
        if self.eventbrite_sync_state != self.EventbriteSyncState.LISTED:
            return ""
        return self.eventbrite_listing_url

    @property
    def eventbrite_listing_url(self) -> str:
        """The event's page on Eventbrite whatever plfog's sync says, else ``""`` with no event (#1438)."""
        return f"https://www.eventbrite.com/e/{self.eventbrite_event_id}" if self.eventbrite_event_id else ""

    # --- Eventbrite listing source ----------------------------------------------------------
    # What core.integrations.eventbrite reads of a class (its ListingSource protocol), each a thin
    # view over the field or property the push read directly before: listing_title = title,
    # listing_summary = subtitle, listing_html = description, listing_faqs() = LOCKED_CLASS_FAQS
    # then own_faqs(), listing_schedule() = the sessions by start, ticket_name = "Series ticket"
    # for a series else "Ticket" (plus "for 2 people" when one covers several), ticket_price_cents = sale_price_cents, ticket_quantity(sold) =
    # spots_remaining + sold, quantity_tracks_sales = True, eventbrite_format_id =
    # EventbriteFormat.CLASS ("9"), listing_image = image, listing_gallery() = gallery_images.

    @property
    def listing_title(self) -> str:
        return self.title

    @property
    def listing_summary(self) -> str:
        return self.subtitle

    @property
    def listing_html(self) -> str:
        return self.description

    def listing_faqs(self) -> list[dict[str, str]]:
        """The locked questions first, then the class's own rows in order (the arrival FAQ stays off Eventbrite)."""
        return [*(dict(faq) for faq in LOCKED_CLASS_FAQS), *self.own_faqs()]

    def listing_schedule(self) -> ListingSchedule:
        """When the listing runs, from one sessions query.

        Every start in order (the description lists them under "Sessions:"), the first start to
        the last end, and sales closing at the registration cutoff (:attr:`registration_closes_at`,
        counted here from the first session already fetched rather than a query of its own) or
        else at the first start. Only a class that :attr:`wants_eventbrite_listing` is asked,
        and that needs a session and rules a flexible class out.
        """
        from core.integrations.eventbrite import ListingSchedule

        sessions = list(self.sessions.order_by("starts_at"))
        first = sessions[0].starts_at
        cutoff = self.registration_cutoff_hours
        return ListingSchedule(
            dates=tuple(session.starts_at for session in sessions),
            starts_at=first,
            ends_at=sessions[-1].ends_at,
            sales_end=first if cutoff is None else first - timedelta(hours=cutoff),
            heading="Sessions:",
        )

    @property
    def ticket_name(self) -> str:
        name = "Series ticket" if self.is_series else "Ticket"
        return f"{name} for {self.people_per_signup} people" if self.people_per_signup > 1 else name

    @property
    def ticket_price_cents(self) -> int:
        return self.sale_price_cents

    def ticket_quantity(self, sold: int) -> int:
        """The ticket quantity that leaves Eventbrite exactly :attr:`spots_remaining` seats to sell.

        Eventbrite's ``quantity_total`` counts the ``sold`` tickets, and those sales are plfog
        registrations already out of ``spots_remaining``, so they are added back.
        """
        return int(self.spots_remaining or 0) + sold

    @property
    def quantity_tracks_sales(self) -> bool:
        """Eventbrite's sales come back as registrations, so the push reads ``quantity_sold`` before an update."""
        return True

    @property
    def eventbrite_format_id(self) -> str:
        return eventbrite_choices.EventbriteFormat.CLASS

    @property
    def listing_image(self) -> ImageFieldFile:
        return self.image

    def listing_gallery(self) -> models.QuerySet[ClassImage]:
        return self.gallery_images.all()

    def eventbrite_listing_check(self, faqs: "Sequence[Mapping[str, str]] | None" = None) -> "ListingCheck":
        """This class's text against Eventbrite's selling rules (#725); the form and the sync both ask here.

        Args:
            faqs: The FAQ rows to check, for a form checking what was posted (an unsaved class
                must pass them); omitted, the class's saved rows (:meth:`own_faqs`).
        """
        from core.integrations.eventbrite import check_listing

        rows = self.own_faqs() if faqs is None else faqs
        return check_listing(self.title, self.subtitle, self.description, rows)

    @property
    def needs_eventbrite_agreement(self) -> bool:
        """Nobody has agreed to Eventbrite's selling rules for this class yet."""
        return self.eventbrite_rules_agreed_at is None

    def agree_to_eventbrite_rules(self, user: "User") -> None:
        """Record who agreed to Eventbrite's selling rules and when; the caller's save writes it."""
        self.eventbrite_rules_agreed_by_id = user.pk
        self.eventbrite_rules_agreed_at = timezone.now()

    @property
    def eventbrite_stage(self) -> eventbrite_choices.EventbriteStage:
        """The Eventbrite tab's badge (#725). A takedown outranks everything: it is never relisted.

        An event plfog published reads Listed until it is ended, whatever a pending edit or a
        failed push says, so taking it off always goes through the confirm modal.
        """
        from core.integrations.eventbrite import EventbriteSync

        stage, state = self.EventbriteStage, self.EventbriteSyncState
        if self.eventbrite_sync_state == state.ENDED and EventbriteSync.TAKEN_DOWN in self.eventbrite_sync_error:
            return stage.TAKEN_DOWN
        if self.eventbrite_published and self.eventbrite_sync_state != state.ENDED:
            return stage.LISTED
        if not self.eventbrite_enabled:
            return stage.OFF
        if self.needs_eventbrite_agreement:
            return stage.NEEDS_AGREEMENT
        if self.eventbrite_sync_state == state.FAILED:
            return stage.FAILED
        return stage.QUEUED

    @property
    def eventbrite_listing_down(self) -> bool:
        """plfog published this listing and Eventbrite now reads it as a draft or deleted: unpublished, taken down or deleted outside plfog."""
        return self.eventbrite_published and self.eventbrite_status in (
            self.EventbriteEventStatus.DRAFT,
            self.EventbriteEventStatus.DELETED,
        )

    @property
    def eventbrite_status_label(self) -> str:
        """Eventbrite's status in a word for the tab; a status Eventbrite adds later reads as sent."""
        status = self.eventbrite_status
        return str(self.EventbriteEventStatus(status).label) if status in self.EventbriteEventStatus.values else status

    def record_eventbrite_insight(self, insight: "ListingInsight") -> bool:
        """Store what Eventbrite says of the listing today (#1438), alerting the Webmasters on a new takedown or deletion.

        The alert goes before the save: a listing plfog published that newly reads as a draft, or
        as deleted, alerts once per change of status, and a failed alert leaves the old status, so
        the next read tries again.
        Writes only these columns through a queryset update, so no save hook, signal or
        ``updated_at`` stamp runs for a read that changed nothing in the class itself.

        Returns:
            Whether this read found the listing newly down and alerted.
        """
        from classes.emails import send_eventbrite_listing_down_alert

        previous = self.eventbrite_status
        self.eventbrite_status = insight.status
        if insight.status != self.EventbriteEventStatus.DELETED:
            # A deleted event has no orders to read; the class keeps the counts it last read.
            self.eventbrite_placed_orders = insight.placed_orders
            self.eventbrite_attendees = insight.attendees
            self.eventbrite_cancelled_orders = insight.cancelled_orders
            self.eventbrite_newest_order_at = insight.newest_order_at
        self.eventbrite_checked_at = timezone.now()
        went_down = self.eventbrite_listing_down and insight.status != previous
        if went_down:
            send_eventbrite_listing_down_alert(self)
        type(self).objects.filter(pk=self.pk).update(
            eventbrite_status=self.eventbrite_status,
            eventbrite_placed_orders=self.eventbrite_placed_orders,
            eventbrite_attendees=self.eventbrite_attendees,
            eventbrite_cancelled_orders=self.eventbrite_cancelled_orders,
            eventbrite_newest_order_at=self.eventbrite_newest_order_at,
            eventbrite_checked_at=self.eventbrite_checked_at,
        )
        return went_down

    @property
    def on_eventbrite(self) -> bool:
        """Switched on for Eventbrite, or with a listing there that has not been ended: price options wait (#1842)."""
        return self.eventbrite_enabled or self.eventbrite_listing_stands

    @property
    def eventbrite_listing_stands(self) -> bool:
        """Whether a listing on Eventbrite was made and has not been ended, whatever the switch says."""
        return bool(self.eventbrite_event_id) and self.eventbrite_sync_state != self.EventbriteSyncState.ENDED

    @property
    def holds_eventbrite_orders(self) -> bool:
        """Someone bought a ticket on Eventbrite, as plfog recorded it; read locally, never from Eventbrite."""
        return self.registrations.exclude(eventbrite_order_id="").exists()

    def submit_to_eventbrite(self, user: "User") -> "ListingCheck":
        """The Eventbrite tab's Submit (#725): check the saved class, then switch it on and list it now.

        A failing class changes nothing and gets its problems back. A passing one records the
        agreement when nobody has agreed yet, saves the switch with the fee and category the
        caller set, and syncs in the request, like the admin's Sync to Eventbrite.

        Raises:
            ValueError: The listing was taken down by Eventbrite; plfog never publishes it again. Or the
                class has price options, which Eventbrite cannot sell yet (#1842).
        """
        if self.has_price_options:
            raise ValueError(EVENTBRITE_REFUSAL)
        if self.eventbrite_stage == self.EventbriteStage.TAKEN_DOWN:
            raise ValueError("Eventbrite took this listing down, so plfog does not submit it again.")
        check = self.eventbrite_listing_check()
        if check.problems:
            return check
        self.eventbrite_enabled = True
        if self.needs_eventbrite_agreement:
            self.agree_to_eventbrite_rules(user)
        self.save(
            update_fields=[
                "eventbrite_enabled",
                "eventbrite_rules_agreed_by",
                "eventbrite_rules_agreed_at",
                "eventbrite_fee_payer",
                "eventbrite_category",
                "eventbrite_subcategory",
                "updated_at",
            ]
        )
        self.sync_eventbrite_listing()
        return check

    def take_off_eventbrite(self) -> None:
        """Switch Eventbrite off for this class, ending a live listing through the usual end path (#725).

        The end path closes sales, then unpublishes; it leaves an event Eventbrite took down as it
        is, and a class with nothing on Eventbrite makes no call at all.
        """
        self.eventbrite_enabled = False
        self.save(update_fields=["eventbrite_enabled", "updated_at"])
        self.mark_eventbrite_edit_saved()

    def sync_eventbrite_listing(self) -> None:
        """Create, update or end this class's Eventbrite listing, and save the sync fields.

        Called in the request by unpublish, cancel, archive, delete and the admin's Sync to
        Eventbrite button, and from the task queue after a publish; a saved edit goes through :meth:`mark_eventbrite_edit_saved`
        and reaches here on the ``retry_eventbrite_pushes`` tick. Best-effort: the service records ``PENDING`` or ``FAILED``
        instead of raising, so Eventbrite never blocks a plfog save. A class never opted in
        and never listed returns without a query.

        A class that fails the listing check here (it was queued, and goes live failing) sends
        its instructor the problems, once per list: only when the problems differ from the
        refusal the class already records, so a retry tick or an unrelated save never repeats it (#725).
        """
        if not self.eventbrite_enabled and not self.eventbrite_event_id:
            return
        from core.integrations.eventbrite import EventbriteSync, sync_listing

        recorded = self.eventbrite_sync_error
        sync_listing(self)
        self.save(
            update_fields=[
                "eventbrite_event_id",
                "eventbrite_ticket_class_id",
                "eventbrite_sync_state",
                "eventbrite_sync_error",
                "eventbrite_synced_at",
                "eventbrite_published",
                "eventbrite_logo_image",
                "updated_at",
            ]
        )
        refusal = self.eventbrite_sync_error
        refused = self.eventbrite_sync_state == self.EventbriteSyncState.FAILED and refusal.startswith(
            EventbriteSync.RULES_REFUSAL
        )
        if refused and refusal != recorded:
            from classes.emails import send_eventbrite_rules_failed

            send_eventbrite_rules_failed(self)

    def mark_eventbrite_edit_saved(self) -> None:
        """After an edit save, leave the listing for ``retry_eventbrite_pushes`` instead of syncing it now.

        Called by every edit save (the admin composer, the published class edit page, the sale
        modal) so the save never waits on Eventbrite: a class that still belongs on Eventbrite is
        marked ``PENDING`` with :attr:`EventbriteSync.EDIT_SAVED` (or ``SYNC_OFF`` while sync is
        off) and the next tick sends it. A save that takes the class off Eventbrite (the opt in
        unchecked, made private, its dates gone) stops selling, so like unpublish it ends the
        live listing in the request. A class never opted in and never listed returns without a query.
        """
        if not self.eventbrite_enabled and not self.eventbrite_event_id:
            return
        state = self.EventbriteSyncState
        if not self.wants_eventbrite_listing:
            if self.eventbrite_event_id and self.eventbrite_sync_state != state.ENDED:
                self.sync_eventbrite_listing()
            return
        if self.needs_eventbrite_agreement:
            return  # nothing goes to Eventbrite until someone agrees, so nothing is queued (#725)
        from core.integrations.eventbrite import EventbriteClient, EventbriteSync

        self.eventbrite_sync_state = state.PENDING
        # A rules refusal stays while the class waits, so the tick that refuses it again knows
        # the instructor already has this list and sends no second email (#725).
        if not self.eventbrite_sync_error.startswith(EventbriteSync.RULES_REFUSAL):
            self.eventbrite_sync_error = (
                EventbriteSync.EDIT_SAVED if EventbriteClient.from_settings().enabled else EventbriteSync.SYNC_OFF
            )
        self.save(update_fields=["eventbrite_sync_state", "eventbrite_sync_error", "updated_at"])

    @classmethod
    def push_eventbrite_quantity_for(cls, pk: int) -> None:
        """The after-commit hook a registration's seat change queues; see :meth:`push_eventbrite_quantity`."""
        cls.objects.get(pk=pk).push_eventbrite_quantity()

    def push_eventbrite_quantity(self) -> None:
        """Set the Eventbrite ticket quantity so its free seats equal :attr:`spots_remaining`.

        Only for a class listed on Eventbrite; anything else returns without a call. Best-effort
        like every push: a failure is saved as the sync state and ``retry_eventbrite_pushes``
        re-runs the whole listing, which carries the quantity too.
        """
        if self.eventbrite_sync_state != self.EventbriteSyncState.LISTED or not self.eventbrite_ticket_class_id:
            return
        from core.integrations.eventbrite import push_ticket_quantity

        if not push_ticket_quantity(self):
            self.save(update_fields=["eventbrite_sync_state", "eventbrite_sync_error", "updated_at"])

    @property
    def active_registration_count(self) -> int:
        """Registrations still on the books: confirmed, pending payment, or waitlisted."""
        return self.registrations.seat_holding().count()

    def live_registration_for_email(self, email: str) -> "Registration | None":
        """The seat-holding registration this email already holds for this class, if any.

        One row at most: ``uq_registration_seat_email`` makes a second one
        impossible. The ordering still matters for the moment between a race's two
        inserts, when the loser has not yet been rejected — the earliest row is the
        one that keeps the seat.

        Args:
            email: The address as the registrant typed it on the form.

        Returns:
            The existing registration, or ``None`` when this email is free to sign up.
        """
        return self.registrations.seat_holding().filter(email=email).order_by("registered_at").first()

    def gift_seat(self, email: str, *, giver: "Member") -> "Registration":
        """Give ``email`` a free confirmed seat in this class, from ``giver`` (Gift a Class, #1703).

        No Stripe, no discount code and no payout: the seat costs $0, its source is Gifted and
        ``gifted_by`` names the giver. The row carries no name yet; the person types it on their
        registration page when they sign the waiver (the finish form Eventbrite seats use). The
        class row is locked while the seat is checked and taken, so two gifts cannot both take
        the last seat. The emails go out from a task queued on commit.

        Args:
            email: Where the person's gifted email goes; the seat is theirs.
            giver: The instructor or admin giving it. Who may give in which class is the
                caller's gate (``GiftClassForm``'s picker).

        Returns:
            The confirmed registration.

        Raises:
            GiftRefusedError: The class closed or filled (its last seats offered to the waitlist count as
                filled), or ``email`` already holds a seat in it.
        """
        from classes.exceptions import GiftRefusedError
        from classes.tasks import send_gifted_seat_notices
        from core.tasks import enqueue_on_commit

        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            if not type(self).objects.giftable().filter(pk=self.pk).exists():
                spots = locked.spots_remaining
                needed = locked.people_per_signup if locked.has_price_options else 1
                if spots is not None and spots < locked.outstanding_waitlist_claims() + needed:
                    raise GiftRefusedError("That class just filled up. Pick another.", field="offering")
                raise GiftRefusedError("That class is no longer open for sign up. Pick another.", field="offering")
            if locked.registrations.seat_holding().filter(email__iexact=email).exists():
                raise GiftRefusedError("That person already has a seat in this class.", field="email")
            registration = Registration(
                class_offering=locked,
                source=RegistrationSource.GIFTED,
                gifted_by=giver,
                first_name="",
                last_name="",
                email=email,
            )
            registration._acting_user = giver.user
            registration.save()
            registration.status = RegistrationStatus.CONFIRMED
            registration.confirmed_at = timezone.now()
            registration.save(update_fields=["status", "confirmed_at"])
            enqueue_on_commit(send_gifted_seat_notices, registration.pk)
        return registration

    @property
    def paid_registration_count(self) -> int:
        """Active registrations that have paid something, so a cancel can name the refund work."""
        return self.registrations.filter(
            status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES,
            amount_paid_cents__gt=0,
        ).count()

    @property
    def cancellation_reason_sentence(self) -> str:
        """The cancellation reason as a full sentence (ends with a period) for member copy."""
        reason = self.cancellation_reason.strip()
        if not reason:
            return ""
        return reason if reason[-1] in ".!?" else f"{reason}."

    @property
    def cancellation_date_label(self) -> str:
        """A human date for the cancellation copy ("Saturday, July 12").

        Falls back to a neutral phrase for a flexibly-scheduled class with no session
        rows, so the copy never renders a bare placeholder.
        """
        starts_at = self.earliest_session_at
        if starts_at is None:
            return "its scheduled date"
        return date_format(localtime(starts_at), "l, F j")

    @property
    def registrant_notice_emails(self) -> list[str]:
        """Every registrant address that should hear about a change to this class.

        Drawn from ``Registration.email`` rather than the linked member, so a **guest**
        registrant (no account, ``member`` is ``NULL``) is reached too. Rows that have
        already left the class (cancelled / refunded) are excluded.
        """
        return list(
            self.registrations.filter(
                status__in=[
                    Registration.Status.PENDING,
                    Registration.Status.CONFIRMED,
                    Registration.Status.WAITLISTED,
                ]
            )
            .exclude(email="")
            .values_list("email", flat=True)
        )

    def outstanding_waitlist_claims(self) -> int:
        """Waitlisted people emailed a claim link whose time to claim has not run out (#1450).

        Each holds a promise of a freed seat for ``ClassSettings.waitlist_claim_window_hours``,
        though the seat itself is not held; a staff Restore must not take it from them. Counted in
        places, so a pair's offer keeps two (#1842).
        """
        return self.registrations.filter(
            status=Registration.Status.WAITLISTED, waitlist_notified_at__gte=ClassSettings.claim_window_start()
        ).places_total()

    def promote_next_from_waitlist(self) -> "Registration | None":
        """Notify the next waitlisted person when a confirmed spot opens.

        Called after a confirmed registration cancels or refunds. Picks the
        oldest WAITLISTED row that hasn't been notified yet, stamps
        ``waitlist_notified_at``, and emails them a claim link. Does
        nothing when no spots have actually opened (e.g. capacity bumps
        elsewhere) or no eligible waitlist row exists.

        Returns the notified registration so callers can introspect for
        logging or tests. A flexible class has no cap and so no waitlist to promote
        from; it answers ``None`` without looking (#545). Only a live class promotes: a
        refund on a cancelled class frees a seat in a class that will not run, so offering
        it would send a claim link to a dead page (#1182).

        With price options (#1842) the place goes to the first person whose option fits what is left,
        so a pair waits for two places while one person behind them can take one. A pair leaving opens
        two places, so more than one person may be told; places already offered are not offered twice.
        """
        if self.status != self.Status.PUBLISHED:
            return None
        spots = self.spots_remaining
        if spots is None or spots <= 0:
            return None
        if not self.has_price_options:
            return self._offer_open_places(spots)
        first = None
        free = spots - self.outstanding_waitlist_claims()
        while free > 0 and (offered := self._offer_open_places(free)) is not None:
            first = first or offered
            free -= offered.places
        return first

    def _offer_open_places(self, places: int) -> "Registration | None":
        """Tell the first person waiting whose signup fits in ``places`` that a spot opened; None when nobody fits."""
        next_up = (
            self.registrations.filter(
                status=Registration.Status.WAITLISTED,
                waitlist_notified_at__isnull=True,
                places__lte=places,
            )
            .order_by("registered_at")
            .first()
        )
        if next_up is None:
            return None
        next_up.waitlist_notified_at = timezone.now()
        next_up.save(update_fields=["waitlist_notified_at"])
        # Lazy imports to avoid a circular dependency between models.py and the
        # emails / activity helpers.
        from classes import activity
        from classes.emails import send_waitlist_spot_opened

        # ``send_waitlist_spot_opened`` emits the single ``waitlist_spot_available`` event
        # that fans out BOTH the claim email (to the registrant) and the in-app row (to the
        # promoted member) — replacing the old dedicated send + the in-app ``dispatch`` that
        # used to follow it here.
        send_waitlist_spot_opened(next_up)
        activity.log(
            CmsActivity.Kind.WAITLIST_NOTIFIED,
            class_offering=self,
            registration=next_up,
        )
        return next_up

    def on_review_decision_recorded(self, row: "ClassApproval") -> None:
        """Lifecycle hook: called by ClassApproval.decide.

        APPROVED, by the guild lead or by an admin: publish immediately (#1183). One
        review per class, so either approval is final, even when another gate is still
        open (an admin stepping in early on a guilded class, or a class re-filed into a
        guild while its admin gate was open). Any remaining undecided approval rows are
        closed as approved with a system note so nothing lingers in reviewer queues; the
        rows stay as history. No admin gate is opened after a guild lead approves.
        CHANGES_REQUESTED / DENIED: bounce back to DRAFT so the instructor
        can edit and resubmit. Per the locked decision in the CMS round 2
        plan (PLAN.md §14, now in git history), a guild-lead denial is
        recoverable (returns to DRAFT) rather than archival; admin-level
        archival is a separate explicit action.
        """
        from classes import activity

        if row.decision == ClassApproval.Decision.APPROVED:
            approver = row.decider
            activity.log(
                CmsActivity.Kind.CLASS_APPROVED,
                class_offering=self,
                actor=approver,
                payload={"role": row.role},
            )
            # Any approval is final: close any still-open gates (an undecided guild-lead
            # row an admin stepped past, or an admin row a guild lead's approval made moot)
            # as approved with a system note so the class drops out of every reviewer queue.
            # The rows are kept as history — decided_by stays NULL because no human decided them.
            closed_by = (
                "an admin gave final approval"
                if row.role == ClassApproval.Role.ADMIN
                else "the guild lead approved the class"
            )
            still_open = self.approvals.filter(decision="").exclude(pk=row.pk)
            closed_tokens = list(still_open.values_list("token", flat=True))
            still_open.update(
                decision=ClassApproval.Decision.APPROVED,
                notes=f"{AUTO_CLOSED_NOTE_PREFIX}{closed_by}.",
                decided_at=timezone.now(),
            )
            # A queryset update fires no save, so the closed gates' bell entries (the
            # reviewer's "A class needs your review") are cleared here, by hand (#894).
            ClassApproval.mark_review_bells_read(closed_tokens)
            # ``ClassApproval.decide`` already refused an unready class before saving
            # the row, so this publish cannot raise on readiness in practice; the guard
            # inside ``publish`` is defense in depth for any other caller.
            self.publish(approver, by_approval=True)
        elif row.decision == ClassApproval.Decision.CHANGES_REQUESTED:
            self.status = self.Status.DRAFT
            self.save(update_fields=["status", "updated_at"])
            activity.log(
                CmsActivity.Kind.CLASS_CHANGES_REQUESTED,
                class_offering=self,
                actor=row.decided_by,
                payload={"role": row.role, "notes_excerpt": (row.notes or "")[:200]},
            )
            # The instructor's "Changes requested" bell row + the rich changes email now
            # both fan out from the single ``instructor_changes_requested`` event emitted by
            # ``classes.emails.send_class_review_decision`` (called by the view right after
            # the decision). Dispatching it here too would double the bell row.
        elif row.decision == ClassApproval.Decision.DENIED:
            self.status = self.Status.DRAFT
            self.save(update_fields=["status", "updated_at"])
            activity.log(
                CmsActivity.Kind.CLASS_DENIED,
                class_offering=self,
                actor=row.decided_by,
                payload={"role": row.role, "notes_excerpt": (row.notes or "")[:200]},
            )

    def add_gallery_images(self, files: list[UploadedFile]) -> None:
        """Create ClassImage rows from uploaded files, appended after existing ones.

        Raises:
            ValidationError: If adding ``files`` would push the offering over
                ``MAX_GALLERY_IMAGES``, or any file is not an image. The batch is
                rejected whole — no rows are created — so the caller can surface one
                clear message.
        """
        from django.core.exceptions import ValidationError

        current = self.gallery_images.count()
        if current + len(files) > MAX_GALLERY_IMAGES:
            raise ValidationError(f"A class can have at most {MAX_GALLERY_IMAGES} images.")
        for img_file in files:
            validate_image_content(img_file)
        for offset, img_file in enumerate(files):
            ClassImage.objects.create(class_offering=self, image=img_file, sort_order=current + offset)

    @property
    def seats_taken(self) -> int:
        """How many of this class's seats are spoken for.

        The one answer to "how full is it", so that every surface rendering
        ``N/capacity`` renders the same N. Narrower than
        ``active_registration_count``, deliberately: a waitlisted person is still on
        the books but holds no seat, so counting them against capacity would make a
        class with room read as full. Each row counts its ``places``: 1, or in a class with price
        options the people its option covers (#1842).
        """
        return self.registrations.filter(status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES).places_total()

    @property
    def seat_holder_count(self) -> int:
        """How many signups hold those seats: :attr:`seats_taken` when each takes one."""
        return self.registrations.filter(status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES).count()

    @property
    def waitlisted_count(self) -> int:
        """How many people are queued for a seat they do not yet hold.

        The twin of :attr:`seats_taken`, and never added to it. Two numbers that each say
        what they count can be rendered side by side ("10 registered, 3 waitlisted")
        without either one claiming to be the other. A single total of the two is the
        number that made the cross-class header disagree with every per-class surface.
        """
        return self.registrations.filter(status=RegistrationStatus.WAITLISTED).count()

    @property
    def spots_remaining(self) -> int | None:
        """Capacity minus current confirmed + pending registrations, or ``None`` for a flexible class.

        A flexible class has no seat cap (#545): students book one at a time with the
        instructor, so there is nothing to be full of and nothing to wait for. ``None`` is
        that answer, and every consumer reads it as unlimited; the stored capacity is never
        read for a flexible class.
        """
        if self.is_flexible:
            return None
        return max(0, self.capacity - self.seats_taken)

    @property
    def is_series(self) -> bool:
        """True when one purchase covers every scheduled session of this offering."""
        return self.scheduling_type == self.SchedulingType.SERIES_PACKAGE

    @property
    def is_single(self) -> bool:
        """True when each ticket is for a single date (the default behaviour)."""
        return self.scheduling_type == self.SchedulingType.SINGLE_SESSION

    @property
    def series_session_count(self) -> int:
        """Number of sessions a series ticket covers (0 for none scheduled yet)."""
        return self.sessions.count()

    @property
    def has_started(self) -> bool:
        """True once the first scheduled session has begun (dated classes only)."""
        earliest = self.earliest_session_at
        return earliest is not None and earliest < timezone.now()

    @property
    def is_bookable(self) -> bool:
        """Whether sign-ups are still open on timing grounds.

        A flexible class is bookable until its last day has passed (and always, with no
        last day). A dated class — single or series — is bookable only until its first
        session starts; you can't join after it has begun. Seat availability is handled
        separately via ``spots_remaining`` (a sold-out future class is still "bookable"
        here and routes to the waitlist).
        """
        if self.scheduling_model == self.SchedulingModel.FLEXIBLE:
            return not self.flexible_window_ended
        earliest = self._first_session_starts_at
        return earliest is not None and earliest >= timezone.now()

    @property
    def _first_session_starts_at(self) -> datetime | None:
        """Earliest session start; reads the ``first_session_at`` annotation when present.

        ``first_session_at`` is the ``bookable()`` / ``upcoming()`` contract: the earliest
        session ever, ``Min("sessions__starts_at")`` with no filter. Those querysets annotate
        it so a catalog or sibling row answers the booking gates with no query of its own;
        any other row runs :attr:`earliest_session_at`. No other queryset may put a different
        fact under that name (a "next upcoming session" annotation is ``next_session_at``).
        An annotation is a snapshot of the sessions at fetch time, which is fine on the
        read-only lists that carry it.
        """
        if hasattr(self, "first_session_at"):
            return cast("datetime | None", self.first_session_at)
        return self.earliest_session_at

    @property
    def registration_closes_at(self) -> datetime | None:
        """When the cutoff shuts registration: the first session minus ``registration_cutoff_hours``.

        None when the cutoff is off, the class is flexible (no start to count from) or it has
        no sessions. A series counts from its first session.
        """
        if self.registration_cutoff_hours is None or self.is_flexible:
            return None
        first = self._first_session_starts_at
        if first is None:
            return None
        return first - timedelta(hours=self.registration_cutoff_hours)

    @property
    def minimum_signups_locked(self) -> bool:
        """Whether a live class's minimum was already decided: registration has closed (#1182).

        Past that moment the sweep has acted, or is about to, so a changed minimum could only
        cancel a class that was set to run. A draft is never locked: it is decided only once live.
        """
        if self.status != self.Status.PUBLISHED:
            return False
        closes_at = self.registration_closes_at
        return closes_at is not None and closes_at <= timezone.now()

    def close_would_cancel_for_minimum(
        self, *, first_session_at: datetime | None, cutoff_hours: int | None, minimum: int | None, now: datetime
    ) -> bool:
        """Whether saving these settings on this saved row would cancel a live class right away (#1182, #1827).

        True when the new first session and cutoff put the close at or before ``now`` with the
        session still ahead (registration closing on this save, or already closed), and its
        confirmed signups are under ``minimum``: the sweep would cancel it on its next run. A
        class whose registration has already closed counts too, since its own instructors may
        raise the minimum after the close. Call it on the row as the database holds it, never
        on a form's instance, which ``is_valid`` has already overwritten with the posted values.
        """
        if self.status != self.Status.PUBLISHED or not minimum or cutoff_hours is None or first_session_at is None:
            return False
        if first_session_at <= now:
            return False
        if first_session_at - timedelta(hours=cutoff_hours) > now:
            return False
        return self.confirmed_signup_count < minimum

    @property
    def confirmed_signup_count(self) -> int:
        """How many signups are confirmed, or people with price options: what the minimum is checked against."""
        return self.registrations.filter(status=RegistrationStatus.CONFIRMED).places_total()

    def registration_status_chips(self) -> list[tuple[str, str]]:
        """The live edit page's status chips (#1827): registration open or closed, seats, minimum.

        Returns:
            ``(text, modifier)`` pairs; the modifier is the chip's colour, empty for none.
        """
        closes_at = self.registration_closes_at
        closed = closes_at is not None and closes_at <= timezone.now()
        chips = [
            ("Registration closed", "closed") if closed else ("Registration open", "open"),
            (f"{self.seats_taken} of {self.capacity} signed up", ""),
        ]
        if self.minimum_signups and closes_at is not None:
            if self.confirmed_signup_count >= self.minimum_signups:
                runs = ": the class runs" if closed else ""
                chips.append((f"Minimum of {self.minimum_signups} met{runs}", "met"))
            else:
                chips.append((f"Minimum of {self.minimum_signups} not met yet", ""))
        return chips

    @property
    def spot_people_note(self) -> str:
        """What buyers read when one spot of this class covers several people (:func:`spot_people_note`).

        Blank with price options: each option says its own number.
        """
        return "" if self.has_price_options else spot_people_note(self.people_per_signup)

    # --- Price options (#1842 part 2) ---------------------------------------------

    @property
    def live_price_options(self) -> list["ClassPriceOption"]:
        """The options offered beside the class's own price, in order; read off a prefetch when there is one."""
        return [option for option in self.price_options.all() if option.removed_at is None]

    @property
    def has_price_options(self) -> bool:
        """Whether buyers pick an option, which is also when capacity and the minimum count people."""
        return bool(self.live_price_options)

    @property
    def price_choices(self) -> list[PriceChoice]:
        """Every price a buyer can pick, the class's own first; empty for a class with one price."""
        options = self.live_price_options
        if not options:
            return []
        own = PriceChoice(
            pk=None,
            name=self.standard_option_name or STANDARD_NAME,
            price_cents=self.price_cents,
            sale_price_cents=self.sale_price_cents,
            people=self.people_per_signup,
            included=self.standard_option_included,
        )
        return [
            own,
            *(
                PriceChoice(
                    pk=option.pk,
                    name=option.name,
                    price_cents=option.price_cents,
                    sale_price_cents=self.option_sale_price(option.price_cents),
                    people=option.people,
                    included=option.included,
                )
                for option in options
            ),
        ]

    def option_sale_price(self, price_cents: int) -> int:
        """:meth:`sale_price_for` for a price option, or its full price where the sale would go too deep.

        The forms refuse a sale and an option that do not fit together. This holds for a price they never
        see: one agreed before the sale was set, or in the class a signup moved from.
        """
        return price_cents if self.sale_goes_too_low(price_cents) else self.sale_price_for(price_cents)

    def sale_goes_too_low(self, price_cents: int) -> bool:
        """Whether the sale running now would bring ``price_cents`` to nothing, or under what Stripe charges."""
        from billing.credit_spend import STRIPE_MIN_CHARGE_CENTS

        if not self.sale_is_active:
            return False
        if self.sale_kind == self.SaleKind.FIXED and (self.sale_amount_cents or 0) >= price_cents:
            return True
        return 0 < self.sale_price_for(price_cents) < STRIPE_MIN_CHARGE_CENTS

    @property
    def lowest_price_cents(self) -> int:
        """The price before any sale of the cheapest choice; the class's price when it has one."""
        return min([self.price_cents, *(option.price_cents for option in self.live_price_options)])

    @property
    def lowest_sale_price_cents(self) -> int:
        """:attr:`lowest_price_cents` after the sale, which takes off every option alike."""
        return self.sale_price_for(self.lowest_price_cents)

    @property
    def has_several_prices(self) -> bool:
        """Whether its options cost different amounts, so one price reads "From $100"."""
        return any(option.price_cents != self.price_cents for option in self.live_price_options)

    @property
    def price_label(self) -> str:
        """The price before any sale as one line prints it: "$95", or "From $100" with several prices."""
        return self._from_price(self.lowest_price_cents)

    @property
    def sale_price_label(self) -> str:
        """:attr:`price_label` after the sale; the same with none running."""
        return self._from_price(self.lowest_sale_price_cents)

    def _from_price(self, lowest_cents: int) -> str:
        """``lowest_cents`` in words, led by "From" when some option costs something else."""
        from classes.templatetags.classes_tags import cents_as_price

        return f"{'From ' if self.has_several_prices else ''}{cents_as_price(lowest_cents)}"

    @property
    def fewest_places(self) -> int:
        """The places its smallest option takes: with fewer left than this, nobody can sign up."""
        return min((choice.people for choice in self.price_choices), default=1)

    def people_held_once_counted(self, people_per_signup: int) -> int:
        """The people already holding a place, counted as price options would: what a first option must fit beside."""
        held = self.registrations.filter(status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES)
        plain = held.filter(option_name="").count()
        return plain * people_per_signup + held.exclude(option_name="").places_total()

    def save_price_options(self, rows: "Sequence[Mapping[str, Any]]") -> None:
        """Save the edit form's option rows, in their order (``classes.forms._PriceOptionsMixin``).

        A row with an ``id`` changes that option, one without is new, and ``removed`` takes it off sale.
        A removed option's row stays, because people may have bought it: their signup keeps pointing at
        it, and what they agreed to is copied on the signup itself.

        The first options on a class that already has signups turn its capacity from signups to people,
        so each earlier signup takes the places of the people it covers from then on. Taking the last one
        off sale turns it back: those take one again. Whoever bought an option keeps its places.
        """
        with transaction.atomic():
            # Signups before the class, the order a payment takes them in, so the two never wait on each other.
            list(self.registrations.select_for_update().order_by("pk").values_list("pk", flat=True))
            type(self).objects.select_for_update().get(pk=self.pk)
            saved = {option.pk: option for option in ClassPriceOption.objects.filter(class_offering=self)}
            counted_people = any(option.removed_at is None for option in saved.values())
            for index, row in enumerate(rows):
                option = saved[row["id"]] if row["id"] else ClassPriceOption(class_offering=self)
                if row["removed"]:
                    option.removed_at = option.removed_at or timezone.now()
                else:
                    option.name = row["name"]
                    option.price_cents = row["price_cents"]
                    option.people = row["people"]
                    option.included = row["included"]
                    option.sort_order = index
                option.save()
            getattr(self, "_prefetched_objects_cache", {}).pop("price_options", None)
            if self.has_price_options != counted_people:
                places = self.people_per_signup if self.has_price_options else 1
                self.registrations.filter(option_name="").update(places=places)

    @property
    def seat_people_note(self) -> str:
        """What Register says at its Seats counter when one seat covers several people (:func:`seat_people_note`)."""
        return "" if self.has_price_options else seat_people_note(self.people_per_signup)

    @property
    def shows_minimum_signups(self) -> bool:
        """Whether the class page tells visitors about the minimum: one is set and a close time decides it."""
        return bool(self.minimum_signups) and self.registration_closes_at is not None

    @property
    def minimum_signups_at_stake(self) -> bool:
        """Whether the minimum can still cancel this class, so a seat count shows it beside capacity.

        The sweep cancels a class under its minimum from the close until its first session starts,
        so that is the window: :attr:`shows_minimum_signups`, the class neither cancelled nor
        archived, and its first session still ahead. Past the close, a class that was not live
        before it is out: the sweep never cancels it. A row carrying the ``first_session_at``
        annotation answers with no query.
        """
        if self.status in (self.Status.CANCELLED, self.Status.ARCHIVED) or not self.shows_minimum_signups:
            return False
        now = timezone.now()
        closes_at = self.registration_closes_at
        if closes_at is not None and closes_at <= now:
            # Past the close only a class live before it is still decided, as due_minimum_cancel reads it.
            live_before_close = self.published_at is None or self.published_at < closes_at
            if self.status != self.Status.PUBLISHED or not live_before_close:
                return False
        first = self._first_session_starts_at
        return first is not None and first > now

    @property
    def registration_open(self) -> bool:
        """Whether a visitor can register right now: :attr:`is_bookable` and before the cutoff.

        At the cutoff instant the class is closed. The queryset twin is
        :meth:`ClassOfferingQuerySet.registration_open`.
        """
        if not self.is_bookable:
            return False
        closes_at = self.registration_closes_at
        return closes_at is None or closes_at > timezone.now()

    # --- Flexible scheduling ----------------------------------------------------

    @property
    def is_flexible(self) -> bool:
        """Students book their day with the instructor instead of a scheduled session."""
        return self.scheduling_model == self.SchedulingModel.FLEXIBLE

    @property
    def default_flexible_booking_line(self) -> str:
        """The standard line under Flexible Scheduling: who the student books with, and inside what.

        Built from the row each time it is read, so a renamed instructor or a window added later
        shows up without anyone retyping the line. The composer pre-fills its booking text box
        with this and stores blank when the instructor leaves it as is (``classes.forms``), which
        is what keeps the line live.
        """
        name = self.public_instructor_names or "your instructor"
        window = "inside this window " if self.has_flexible_window else ""
        return f"After you register, you'll book your session directly with {name} and pick a day {window}that works for both of you."

    @property
    def flexible_booking_line(self) -> str:
        """What the class page shows: the instructor's own text when they wrote one, else the standard line."""
        return self.flexible_booking_text.strip() or self.default_flexible_booking_line

    @property
    def has_flexible_window(self) -> bool:
        """A flexible class with a first day, a last day, or both."""
        return self.is_flexible and (self.flexible_starts_on is not None or self.flexible_ends_on is not None)

    @property
    def flexible_window_label(self) -> str:
        """The window as members read it, or "" for a class with none.

        "Nov 2 to Dec 1, 2026" when both days are set (the year once when they share it),
        "From Nov 2, 2026" with only a first day, "Through Dec 1, 2026" with only a last day.
        The word "to" sits between two dates, never a dash.
        """
        if not self.is_flexible:
            return ""
        starts_on, ends_on = self.flexible_starts_on, self.flexible_ends_on
        if starts_on is not None and ends_on is not None:
            first = date_format(starts_on, "M j" if starts_on.year == ends_on.year else "M j, Y")
            return f"{first} to {date_format(ends_on, 'M j, Y')}"
        if starts_on is not None:
            return f"From {date_format(starts_on, 'M j, Y')}"
        if ends_on is not None:
            return f"Through {date_format(ends_on, 'M j, Y')}"
        return ""

    @property
    def flexible_window_ended(self) -> bool:
        """The last day is set and behind us, on the site's local date."""
        return self.is_flexible and flexible_window_has_ended(self.flexible_ends_on)

    def apply_scheduling_model(self) -> None:
        """Shed the session rows a flexible class cannot use.

        Every composer save path calls this right after the session formset saves: a class
        saved as Flexible drops every session it had, the rows that POST just wrote included,
        so its page never renders a schedule. A class saved as Fixed keeps its sessions; its
        window is already cleared by the form.
        """
        if self.is_flexible:
            self.sessions.all().delete()

    @property
    def sale_is_active(self) -> bool:
        """A sale counts only when switched on, the class is paid, and the matching
        amount is set. The form guarantees consistency, but a stray admin/import edit
        must not crash the catalog — so we re-check the amount defensively."""
        if not self.sale_enabled or self.price_cents <= 0:
            return False
        if self.sale_kind == self.SaleKind.PERCENT:
            return bool(self.sale_percent)
        return bool(self.sale_amount_cents)

    @property
    def sale_price_cents(self) -> int:
        """Public (non-member) price after the sale. Equals price_cents when no sale is
        active, so callers can use it unconditionally in place of price_cents."""
        return self.sale_price_for(self.price_cents)

    def sale_price_for(self, price_cents: int) -> int:
        """``price_cents`` after this class's sale, which works on every price option the same (#1842)."""
        if not self.sale_is_active:
            return price_cents
        if self.sale_kind == self.SaleKind.PERCENT:
            return int(price_cents * (100 - self.sale_percent) / 100)  # type: ignore[operator]
        return max(0, price_cents - self.sale_amount_cents)  # type: ignore[operator]

    @property
    def sale_savings_display(self) -> str:
        """Short 'what you save' string for the badge/banner pill — '20% off' or '$15 off'.

        Empty string when no sale is active.
        """
        if not self.sale_is_active:
            return ""
        if self.sale_kind == self.SaleKind.PERCENT:
            return f"{self.sale_percent}% off"
        # Whole dollars drop decimals, matching cents_as_price. sale_amount_cents is
        # always > 0 and < price here (guaranteed active + validated).
        dollars, rem = divmod(self.sale_amount_cents, 100)  # type: ignore[operator]
        money = f"${dollars}" if rem == 0 else f"${dollars}.{rem:02d}"
        return f"{money} off"

    def turn_sale_off(self) -> None:
        """Switch the sale off, keeping the dormant amounts so it can be switched back on as it was.

        Skips the sale validation on purpose: an instructor must always be able to end a
        sale even when the stored amounts have gone stale against a changed price.
        """
        self.sale_enabled = False
        self.save(update_fields=["sale_enabled", "updated_at"])
        self.mark_eventbrite_edit_saved()

    @property
    def sale_banner_display(self) -> str:
        """The banner headline to render, always non-empty. The form fills the default
        on blank, but a non-form edit (admin bulk action, shell, CMS import) can leave
        the text empty — so the render path falls back to the default too, and a
        blank-text sale row never shows a headless banner."""
        return self.sale_banner_text.strip() or DEFAULT_SALE_BANNER_TEXT

    @property
    def description_text(self) -> str:
        """The description as plain text, for a feed or a tag: editor HTML flattened, legacy text as is."""
        return rich_body_to_text(self.description or "")

    @property
    def hero_source_url(self) -> str:
        """The class's own hero photo before any crop, as a URL, or "" when it has none.

        The composer's cropper mounts on this, never on the cropped copy, because the box
        is stored in this file's pixels. The category fallback is deliberately NOT here:
        this is the photo the class itself owns, which is what the editor and the
        readiness checklist ask about.
        """
        if self.image:
            return self.image.url
        return ""

    @property
    def hero_image_url(self) -> str:
        """The class's own hero photo as every surface shows it, or "" when it has none.

        The copy cut to the crop box (:meth:`render_hero_crop`) wins, so the banner, the
        catalog card, the flyer and the composer's card frames all show what was inside
        the box; otherwise :attr:`hero_source_url`, the original upload.
        """
        if self.hero_cropped:
            return self.hero_cropped.url
        return self.hero_source_url

    @property
    def card_photo_url(self) -> str:
        """The photo a catalog card shows: :attr:`hero_image_url`, else the category's hero, else ``""``.

        One rule for every card that pictures a class: the catalog (``_class_card_media.html``,
        whose own photo branch adds the crop position and the composer's live bindings) and the
        featured card of Home's Upcoming queue (#937). With ``""`` the card has no picture of the class at all.
        """
        if self.hero_image_url:
            return self.hero_image_url
        if self.category.hero_image:
            return str(self.category.hero_image.url)
        return ""

    @property
    def is_demo(self) -> bool:
        """True for seeded demo content — a ``demo-`` slug or a ``[DEMO]`` title.

        The row-level counterpart of the ``demo-`` slug gate in
        :meth:`ClassOfferingQuerySet.public`, deliberately a little wider: the slug is
        the machine-readable marker every seeder sets, while ``[DEMO]`` in the title is
        the convention a human follows by hand. Something announced to the whole
        makerspace should be held back on either signal, not only the tidy one.
        """
        return self.slug.startswith(DEMO_SLUG_PREFIX) or self.title.strip().upper().startswith(DEMO_TITLE_PREFIX)

    @property
    def has_hero_photo(self) -> bool:
        """Whether the class carries its own hero photo."""
        return bool(self.image)

    @property
    def display_images(self) -> list[dict]:
        """Ordered image list for the public detail gallery.

        Combines the hero (offering.image) with the gallery_images rows. When
        no images at all are uploaded, falls back to the category hero so the
        detail page never renders an empty hero. Each entry is ``{"url": str,
        "alt": str, "position": str}`` so the template doesn't need to know whether a
        row came from a ClassImage or the ClassOffering itself; ``position`` is the CSS
        ``object-position`` the gallery frame crops it around.
        """
        items: list[dict] = []
        if self.image:
            # hero_image_url and hero_object_position are a pair: the cropped copy sits at its centre.
            items.append({"url": self.hero_image_url, "alt": self.title, "position": self.hero_object_position})
        items.extend(self.gallery_display_images)
        if not items and self.category and self.category.hero_image:
            items.append({"url": self.category.hero_image.url, "alt": self.category.name, "position": "50% 50%"})
        return items

    @property
    def gallery_display_images(self) -> list[dict]:
        """Gallery rows only — no hero and no category fallback.

        Feeds the gallery block above the public detail page's booking card, which
        should render nothing at all when the class has no gallery shots of its own
        (the hero already leads the page). The first row is the cover: the instructor's
        Make cover button moves a photo to the front of ``sort_order``.
        """
        return [
            {"url": gi.image.url, "alt": gi.alt_text or self.title, "position": gi.object_position}
            for gi in self.gallery_images.all()
        ]

    def own_faqs(self) -> list[dict]:
        """The class's own ``ClassFaq`` rows in order, minus any asking a locked question.

        A row asking one of the ``LOCKED_CLASS_FAQS`` (as ``is_locked_class_faq`` matches) is
        skipped, so the locked copy is the only answer to it anywhere the FAQ shows. Each entry
        is ``{"question": str, "answer": str}``.
        """
        return [
            {"question": faq.question, "answer": faq.answer}
            for faq in self.faqs.all()
            if not is_locked_class_faq(faq.question)
        ]

    @property
    def display_faqs(self) -> list[dict]:
        """Question/answer pairs for the public detail page's Questions section.

        The ``LOCKED_CLASS_FAQS`` first, with the code's copy; then the class's own rows
        (:meth:`own_faqs`), or the site-wide ``DEFAULT_CLASS_FAQS`` when it has none. The
        arrival FAQ (``ARRIVAL_CLASS_FAQ``) is site policy too (the building is locked), so it
        is always appended unless a custom row already asks the same question. Each entry is
        ``{"question": str, "answer": str}`` with plain-text answers (the template runs them
        through urlize/linebreaks).
        """
        own = self.own_faqs() or [dict(faq) for faq in DEFAULT_CLASS_FAQS]
        faqs = [*(dict(faq) for faq in LOCKED_CLASS_FAQS), *own]
        if not any(faq["question"] == ARRIVAL_CLASS_FAQ["question"] for faq in faqs):
            faqs.append(dict(ARRIVAL_CLASS_FAQ))
        return faqs

    @property
    def has_submittable_image(self) -> bool:
        """Whether this class carries the photos required to submit for review.

        True when the offering has BOTH its own hero AND at least one gallery photo.
        The uploaded ``image`` is the class's own photo; the
        Category/Guild-Type hero fallback that ``display_images`` leans on is
        deliberately excluded: a class must supply its own photos before it can go
        to a reviewer.
        """
        return self.has_hero_photo and self.gallery_images.exists()

    @property
    def needs_photo_nudge(self) -> bool:
        """Whether to gently suggest adding more gallery photos.

        Classes with three or more gallery photos tend to draw more sign-ups,
        so below that we surface a soft suggestion. This is advisory only — it
        never blocks submission (that gate is ``has_submittable_image``).
        """
        return self.gallery_images.count() < 3

    # --- Derived lifecycle --------------------------------------------------

    @property
    def _last_session_ends_at(self) -> datetime | None:
        """Latest session end; reads the ``with_lifecycle_inputs`` annotation when present."""
        annotated = getattr(self, "last_session_at", None)
        if annotated is not None or hasattr(self, "last_session_at"):
            return annotated
        return self.sessions.aggregate(last=Max("ends_at"))["last"]

    @property
    def _has_open_guild_gate(self) -> bool:
        annotated = getattr(self, "open_guild_gate", None)
        if annotated is not None:
            return bool(annotated)
        return self.approvals.filter(role=ClassApproval.Role.GUILD_LEAD, decision="").exists()

    @property
    def open_guild_lead_approval(self) -> ClassApproval | None:
        """This class's undecided ``GUILD_LEAD`` approval row, or None.

        The row carries the token a guild lead follows to review the class without admin
        access, so both review queues — the teaching dashboard's and the guild page's —
        need the row itself rather than the existence check ``_has_open_guild_gate``
        makes. Read from ``approvals.all()`` so a caller that prefetched pays no query.
        """
        return next(
            (a for a in self.approvals.all() if a.role == ClassApproval.Role.GUILD_LEAD and not a.decision),
            None,
        )

    @property
    def review_queue_gate(self) -> ClassApproval | None:
        """The gate a reviewer queue row links to: the open guild lead gate, or a guildless class's open Admin gate (#1804).

        Read from ``approvals.all()`` like :attr:`open_guild_lead_approval`, so a prefetching
        queue pays no query.
        """
        if self.is_guildless:
            return next(
                (a for a in self.approvals.all() if a.role == ClassApproval.Role.ADMIN and not a.decision),
                None,
            )
        return self.open_guild_lead_approval

    def _guild_lead_row_speaks_here(self, row: "ClassApproval") -> bool:
        """Does this guild-lead row say anything about the guild the class is filed under now?

        A **decided** row is a statement by one guild, so it counts only for the guild it
        was opened for. Move a class to a second guild and back and there are two approved
        rows standing; reading the newest would credit the second guild's lead on the first
        guild's pipeline, naming a person that guild's staff have never met. Stamping the
        guild is what makes that answerable, and this is where the answer is read.

        An **undecided** row is not a statement, it is the live gate, so it counts wherever
        the class currently sits. Filtering it the same way would leave a moved class with
        no open step on any pipeline while its gate is demonstrably open.

        A decided row carrying no guild speaks for nobody. Reading it as "speaks here"
        would be kinder to rows that predate the field, but ``opened_for_guild`` is
        ``SET_NULL``, so deleting a guild blanks the stamp on rows that were decided years
        after it shipped. Null cannot mean "from before we checked" while it also means
        "the guild that approved this is gone", and of the two readings only one is safe.
        The cost is that pre-migration rows lose their pipeline credit, which is a label on
        a strip, not a gate.
        """
        return not row.decision or (
            row.opened_for_guild_id is not None and row.opened_for_guild_id == self.category.guild_id
        )

    @property
    def _is_bounced(self) -> bool:
        annotated = getattr(self, "bounced", None)
        if annotated is not None:
            return bool(annotated)
        return self.approvals.filter(decision__in=_BOUNCE_DECISIONS).exists()

    @property
    def _has_gallery_photo(self) -> bool:
        """A gallery row exists; reads the ``with_readiness_inputs`` annotation when present."""
        annotated = getattr(self, "has_gallery_photo", None)
        if annotated is not None:
            return bool(annotated)
        return self.gallery_images.exists()

    @property
    def _has_future_session(self) -> bool:
        """A session starts from now on; reads the ``with_readiness_inputs`` annotation when present."""
        annotated = getattr(self, "has_future_session", None)
        if annotated is not None:
            return bool(annotated)
        return self.sessions.filter(starts_at__gte=timezone.now()).exists()

    @property
    def latest_bounce_row(self) -> "ClassApproval | None":
        """The most recent CHANGES_REQUESTED / DENIED row, if any.

        Ordered by ``decided_at``, falling back to ``created_at`` for a row that was never
        stamped, so this agrees with :attr:`_is_bounced` and the ``bounced`` annotation
        (neither of which requires a stamp). Reads ``approvals.all()`` so a prefetched
        list resolves it with no query.
        """
        rows = [row for row in self.approvals.all() if row.decision in _BOUNCE_DECISIONS]
        if not rows:
            return None
        return max(rows, key=lambda row: row.decided_at or row.created_at)

    @property
    def lifecycle(self) -> "ClassOffering.Lifecycle":
        """Where this class is, resolved from status, approval rows, and sessions.

        Resolution order: ARCHIVED, CANCELLED, PENDING with an open guild-lead row
        (AWAITING_GUILD_LEAD), other PENDING (AWAITING_ADMIN), DRAFT with a bouncing row
        (CHANGES_REQUESTED), other DRAFT, PUBLISHED dated and finished (COMPLETED), other
        PUBLISHED (UPCOMING). A flexible published class completes the day after its last
        day and never with no last day; a dated published class with no sessions reads
        Upcoming with a "No dates yet" note while ``bookable()`` keeps it out of the catalog.
        """
        status = self.status
        if status == self.Status.ARCHIVED:
            return self.Lifecycle.ARCHIVED
        if status == self.Status.CANCELLED:
            return self.Lifecycle.CANCELLED
        if status == self.Status.PENDING:
            return self.Lifecycle.AWAITING_GUILD_LEAD if self._has_open_guild_gate else self.Lifecycle.AWAITING_ADMIN
        if status == self.Status.DRAFT:
            return self.Lifecycle.CHANGES_REQUESTED if self._is_bounced else self.Lifecycle.DRAFT
        if self.scheduling_model == self.SchedulingModel.FIXED:
            last = self._last_session_ends_at
            if last is not None and last < timezone.now():
                return self.Lifecycle.COMPLETED
        elif self.flexible_window_ended:
            return self.Lifecycle.COMPLETED
        return self.Lifecycle.UPCOMING

    @property
    def _guild_name(self) -> str:
        if self.category_id and self.category.guild is not None:
            return self.category.guild.name
        return ""

    @property
    def lifecycle_label(self) -> str:
        """The badge text: the lifecycle label, naming the guild while a lead holds the class."""
        lifecycle = self.lifecycle
        if lifecycle == self.Lifecycle.AWAITING_GUILD_LEAD and self._guild_name:
            return f"With guild lead ({self._guild_name})"
        return str(lifecycle.label)

    @property
    def lifecycle_note(self) -> str:
        """The stage detail behind the badge: guild name, reviewer note, end date, or no-dates note."""
        lifecycle = self.lifecycle
        if lifecycle == self.Lifecycle.AWAITING_GUILD_LEAD:
            return self._guild_name
        if lifecycle == self.Lifecycle.CHANGES_REQUESTED:
            row = self.latest_bounce_row
            if row is None:
                return ""
            verb = "asked for changes" if row.decision == ClassApproval.Decision.CHANGES_REQUESTED else "declined it"
            who = "The guild lead" if row.role == ClassApproval.Role.GUILD_LEAD else "An admin"
            excerpt = " ".join((row.notes or "").split())
            return f"{who} {verb}: {excerpt}" if excerpt else f"{who} {verb}."
        if lifecycle == self.Lifecycle.COMPLETED:
            if self.is_flexible:
                ends_on = self.flexible_ends_on
                return f"Ended {date_format(ends_on, 'M j')}" if ends_on is not None else ""
            last = self._last_session_ends_at
            return f"Ended {date_format(localtime(last), 'M j')}" if last is not None else ""
        if (
            lifecycle == self.Lifecycle.UPCOMING
            and self.scheduling_model == self.SchedulingModel.FIXED
            and self._last_session_ends_at is None
        ):
            return "No dates yet"
        return ""

    # --- Readiness ------------------------------------------------------------

    def readiness(self) -> list[ReadinessItem]:
        """The submit checklist: five things a class needs before a reviewer sees it."""
        return readiness_items(
            has_hero=self.has_hero_photo,
            has_gallery=self._has_gallery_photo,
            description=self.description,
            scheduling_model=self.scheduling_model,
            flexible_window_ended=self.flexible_window_ended,
            has_future_session=self._has_future_session,
            capacity=self.capacity,
        )

    @property
    def is_ready(self) -> bool:
        return all(item.ok for item in self.readiness())

    def readiness_error(self, verb: str) -> str:
        """The one-line error naming every failing readiness item: "Not ready to submit: Add at least one date."."""
        return readiness_error_text(self.readiness(), verb)

    def submit_blocker(self) -> str:
        """Why the quick Submit button is disabled: the readiness error, or "" when the class is ready.

        One ``readiness()`` read for both the decision and the hint, so a list row costs no
        more than the checklist itself (nothing at all on a ``with_readiness_inputs`` queryset).
        """
        items = self.readiness()
        if all(item.ok for item in items):
            return ""
        return readiness_error_text(items, "submit")

    @property
    def first_gate_label(self) -> str:
        """Who reviews first, for the honest submit message: "the guild lead (Woodshop)" or "an admin"."""
        if ClassApproval.Role.GUILD_LEAD in self.required_review_roles:
            return f"the guild lead ({self._guild_name})"
        return "an admin"

    # --- Review pipeline ------------------------------------------------------

    @staticmethod
    def _decider_name(row: "ClassApproval") -> str:
        user = row.decided_by
        if user is None:
            return ""
        return user_name_or_email(user)

    def _pipeline_detail(self, row: "ClassApproval") -> str:
        """Tooltip text for a decided row: "Approved by Sam, Sep 3" / "Waiting since Sep 1"."""
        if not row.decision:
            return f"Waiting since {date_format(localtime(row.created_at), 'M j')}"
        verb = {
            ClassApproval.Decision.APPROVED: "Approved",
            ClassApproval.Decision.CHANGES_REQUESTED: "Changes requested",
            ClassApproval.Decision.DENIED: "Declined",
        }[ClassApproval.Decision(row.decision)]
        who = self._decider_name(row)
        when = date_format(localtime(row.decided_at), "M j") if row.decided_at else ""
        parts = [f"{verb} by {who}" if who else verb]
        if when:
            parts.append(when)
        return ", ".join(parts)

    def review_pipeline(self) -> ReviewPipeline:
        """The review pipeline strip: Submitted, one review step, Live (#1183).

        One review per class, so one review step: "With the guild lead" for a class whose
        guild has a lead, "With an admin" otherwise. The step reads the row that decides the
        class: its open gate while it waits, else the bounce that sent it back, else the
        newest decision someone actually made. A gate closed automatically when another
        reviewer approved is skipped, so an admin who approved a guilded class early is the
        one credited, and the step says "With an admin". Never errors on any status:
        cancelled and archived classes render their last known strip under a muted
        headline, and legacy rows from the old two step review are read as they are.
        """
        status = self.status
        is_pending = status == self.Status.PENDING
        is_draft = status == self.Status.DRAFT
        muted = status in (self.Status.CANCELLED, self.Status.ARCHIVED)
        was_live = status == self.Status.PUBLISHED or (muted and self.published_at is not None)
        rows = sorted(self.approvals.all(), key=lambda row: row.created_at)
        bounce = self.latest_bounce_row
        bounced = is_draft and bounce is not None

        if is_pending or was_live or bounce is not None or rows:
            first_step = PipelineStep("submitted", "Submitted", "done")
        elif is_draft:
            # Never submitted: a gold "Submitted" dot here read as "this was submitted".
            first_step = PipelineStep("submitted", "In draft", "draft")
        else:
            first_step = PipelineStep("submitted", "Submitted", "ahead")
        steps = [first_step]

        row = bounce if bounced else self._deciding_review_row(rows, prefer_open=not is_draft)
        role = row.role if row is not None else self.required_review_roles[0]
        key, label = (
            ("guild_lead", "With the guild lead")
            if role == ClassApproval.Role.GUILD_LEAD
            else ("admin", "With an admin")
        )
        if row is None and is_pending:
            # A pending class with no gate at all (legacy data) still names who it waits on.
            waiting_on = "the guild lead" if key == "guild_lead" else "an admin"
            steps.append(PipelineStep(key, label, "current", detail=f"Waiting on {waiting_on}"))
        else:
            steps.append(self._pipeline_step(key, label, row, was_live, is_pending or muted))
        steps.append(PipelineStep("live", "Live", "done" if was_live else "ahead"))

        headline = self._pipeline_headline(steps, bounce if bounced else None, was_live, muted)
        note = " ".join((bounce.notes or "").split()) if bounced and bounce is not None else ""
        return ReviewPipeline(
            steps=tuple(steps),
            headline=headline,
            note=note,
            is_live=status == self.Status.PUBLISHED,
            is_bounced=bounced,
            muted=muted,
        )

    def _deciding_review_row(self, rows: "list[ClassApproval]", *, prefer_open: bool) -> "ClassApproval | None":
        """The row the review step reads, from ``rows`` oldest first: open gate, else newest real decision.

        A guild lead row counts only where it speaks for the guild the class is filed under
        now (:meth:`_guild_lead_row_speaks_here`). A gate closed automatically by another
        reviewer's approval is never the one credited while a real decision exists. An open
        gate wins only under ``prefer_open``: on a draft it is a leftover nobody is waiting on.
        """
        rows = [
            row for row in rows if row.role != ClassApproval.Role.GUILD_LEAD or self._guild_lead_row_speaks_here(row)
        ]
        open_rows = [row for row in rows if not row.decision]
        if open_rows and prefer_open:
            # The guild lead's open gate is who the class waits on; an admin row opened beside
            # it is an early override, not a second stage (as ``classes.overdue`` reads it).
            lead_rows = [row for row in open_rows if row.role == ClassApproval.Role.GUILD_LEAD]
            return (lead_rows or open_rows)[-1]
        decided = [
            row
            for row in rows
            if row.decision
            and not (row.decided_by_id is None and (row.notes or "").startswith(AUTO_CLOSED_NOTE_PREFIX))
        ]
        if decided:
            return decided[-1]
        return rows[-1] if rows else None

    def _pipeline_step(
        self,
        key: str,
        label: str,
        row: "ClassApproval | None",
        was_live: bool,
        may_be_current: bool,
    ) -> PipelineStep:
        """Resolve one reviewer step from its row: done, current, changes requested, or ahead."""
        if row is not None and row.decision in _BOUNCE_DECISIONS:
            return PipelineStep(
                key, label, "changes_requested", self._pipeline_detail(row), " ".join(row.notes.split())
            )
        if was_live or (row is not None and row.decision == ClassApproval.Decision.APPROVED):
            detail = self._pipeline_detail(row) if row is not None and row.decision else ""
            return PipelineStep(key, label, "done", detail)
        if row is not None and not row.decision and may_be_current:
            return PipelineStep(key, label, "current", self._pipeline_detail(row))
        return PipelineStep(key, label, "ahead")

    def _pipeline_headline(
        self,
        steps: list[PipelineStep],
        bounce: "ClassApproval | None",
        was_live: bool,
        muted: bool,
    ) -> str:
        if self.status == self.Status.CANCELLED:
            return "Cancelled"
        if self.status == self.Status.ARCHIVED:
            return "Archived"
        if self.status == self.Status.PUBLISHED:
            when = date_format(localtime(self.published_at), "M j") if self.published_at else ""
            return f"Live since {when}" if when else "Live"
        if bounce is not None:
            who = "the guild lead" if bounce.role == ClassApproval.Role.GUILD_LEAD else "an admin"
            verb = "Changes requested" if bounce.decision == ClassApproval.Decision.CHANGES_REQUESTED else "Declined"
            return f"{verb} by {who}"
        current = next((step for step in steps if step.state == "current"), None)
        if current is None:
            return "Not submitted yet"
        if current.key == "guild_lead":
            return (
                f"Waiting on the guild lead ({self._guild_name})" if self._guild_name else "Waiting on the guild lead"
            )
        return "Waiting on an admin"

    @property
    def first_upcoming_session_at(self) -> datetime | None:
        session = self.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at").first()
        return session.starts_at if session else None

    @property
    def earliest_session_at(self) -> datetime | None:
        """First session ever — past or future. Used as fallback when no upcoming session exists."""
        session = self.sessions.order_by("starts_at").first()
        return session.starts_at if session else None

    @staticmethod
    def _truncate(text: str, limit: int) -> str:
        """Trim ``text`` to at most ``limit`` chars on a word boundary with an ellipsis.

        Never cuts a word in half: when truncation is needed we keep whole words
        and append a single ``…`` (U+2026). Only when the first word alone is
        longer than the window do we hard-cut mid-word.

        Args:
            text: The source string (already plain text, whitespace-collapsed).
            limit: The maximum allowed length of the returned string.

        Returns:
            ``text`` unchanged when it already fits, otherwise a word-bounded
            prefix ending in ``…`` whose length is ``<= limit``.
        """
        if len(text) <= limit:
            return text
        window = text[: limit - 1]
        cut = window.rsplit(" ", 1)[0] if " " in window else window
        return f"{cut.rstrip(' -–—,;:.')}…"

    @property
    def seo_title(self) -> str:
        """≤60-char class-identifying title for the page ``<title>``.

        The date-stripped title, then the instructor when they fit and the title does not
        already name them. No date: the page is the class's, across all its dates (#1260). The
        page template adds the brand once, within the same budget.

        Returns:
            A plain-text title of length 1–60 (HTML auto-escaped at render time).
        """
        from classes.templatetags.classes_tags import strip_date_suffix

        result = strip_date_suffix(self.title).strip()
        name = self.public_instructor_names.strip()
        if name:
            first_name = name.split(" ")[0]
            # Skip the instructor segment when the title already names them, so
            # "Blacksmithing 101 with Glen" + instructor "Glen Morris" doesn't
            # read "... with Glen with Glen Morris".
            # The first name as a whole word anywhere counts too (#1259): "Make a Cup w/ Anjali" names her already.
            mentions_instructor = name.lower() in result.lower() or bool(
                re.search(rf"\b{re.escape(first_name)}\b", result, re.IGNORECASE)
            )
            candidate = f"{result} with {name}"
            if name and not mentions_instructor and len(candidate) <= 60:
                result = candidate
        return self._truncate(result, 60)

    @property
    def seo_description(self) -> str:
        """≤160-char plain-text meta description for the page ``<head>``.

        Uses the offering's own description with HTML stripped and whitespace
        collapsed; when blank, falls back to a category-aware sentence so every
        page still emits a meaningful, distinct description. Trimmed on a word
        boundary so it never ends mid-word.

        Returns:
            A plain-text description of length 1–160 (HTML auto-escaped at
            render time).
        """
        from classes.templatetags.classes_tags import strip_date_suffix

        raw = " ".join(self.description_text.split())
        if not raw:
            base = strip_date_suffix(self.title).strip()
            raw = f"{base} at Past Lives Makerspace in Portland, OR. {self.category.name} class — register online."
        return self._truncate(raw, 160)

    def event_json_ld(self) -> dict[str, Any] | None:
        """This class as a schema.org Event for the page's JSON-LD (#1259), or ``None`` without a start.

        A dated class starts at its next session (its first, once all have begun) and ends with
        its last; a flexible class spans its window, and has no Event without a first day.
        """
        return self._event_json_ld(self.spots_remaining)

    def _event_json_ld(self, spots: int | None) -> dict[str, Any] | None:
        """:meth:`event_json_ld` with the seats left given, so a page listing several dates counts them once."""
        from urllib.parse import urlsplit

        from classes.templatetags.classes_tags import strip_date_suffix
        from core.seo import MAKERSPACE_PLACE
        from core.urls_util import book_absolute_url

        if self.is_flexible:
            start: date_type | datetime | None = self.flexible_starts_on
            end: date_type | datetime | None = self.flexible_ends_on
        else:
            # Read off ``sessions.all()``, so a page that prefetched them asks nothing per date.
            sessions = sorted(self.sessions.all(), key=lambda session: session.starts_at)
            now = timezone.now()
            upcoming = [session.starts_at for session in sessions if session.starts_at >= now]
            start = upcoming[0] if upcoming else (sessions[0].starts_at if sessions else None)
            end = max((session.ends_at for session in sessions), default=None)
        if start is None:
            return None
        data: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Event",
            "name": strip_date_suffix(self.title).strip(),
            "description": self.seo_description,
            "startDate": start.isoformat(),
            "eventStatus": "https://schema.org/EventScheduled",
            "eventAttendanceMode": "https://schema.org/OfflineEventAttendanceMode",
            "location": MAKERSPACE_PLACE,
            "url": self.public_url,
            "offers": self._offers_json_ld(
                {
                    "availability": "https://schema.org/SoldOut" if spots == 0 else "https://schema.org/InStock",
                    "url": self.public_url,
                }
            ),
        }
        if end is not None:
            data["endDate"] = end.isoformat()
        image = self.hero_image_url
        if image:
            data["image"] = [image if urlsplit(image).netloc else book_absolute_url(image)]
        return data

    def _offers_json_ld(self, extra: dict[str, str]) -> dict[str, str] | list[dict[str, str]]:
        """The class's price as a schema.org Offer, or one named Offer for each price option (#1842)."""

        def offer(price_cents: int, name: dict[str, str]) -> dict[str, str]:
            price = {"price": f"{price_cents / 100:.2f}", "priceCurrency": "USD"}
            return {"@type": "Offer", **name, **price, **extra}

        choices = self.price_choices
        if not choices:
            return offer(self.price_cents, {})
        return [offer(choice.price_cents, {"name": choice.name}) for choice in choices]

    def booking_event_json_ld(self, spots: int | None) -> dict[str, Any] | None:
        """:meth:`event_json_ld` pointing at this run's own register page, for a class page listing its dates (#1260).

        ``spots`` is the seats left, already counted for the page (``spots_remaining_map``).
        """

        from core.urls_util import book_absolute_url

        data = self._event_json_ld(spots)
        if data is None:
            return None
        register_url = book_absolute_url(self.register_path)
        data["url"] = register_url
        offers = data["offers"]
        for offer in offers if isinstance(offers, list) else [offers]:
            offer["url"] = register_url
        return data

    def finalize_recurring_slug(self) -> None:
        """Overwrite the provisional slug with the canonical date-stamped one.

        Called once during creation, right after the offering's sessions are
        attached, so the public URL reads ``slugify(title)-YYYY-MM-DD`` where the
        date is the offering's first session date (:attr:`earliest_session_at`,
        resolved in local time). When the offering has no sessions yet, the
        creation date is used instead. A same-day collision with an existing
        slug falls back to a ``-2``, ``-3``, … tiebreak. Full date — not just
        month + year — because the same class can recur several times in one
        month.

        Local time matters: an aware session datetime stored in UTC can fall on
        a different calendar day than the class's local date, so we convert with
        ``localtime`` / ``localdate`` before formatting.

        This is a create-only finalizer — it is never called from an edit flow,
        so a published offering's slug (and any already-indexed URL) never
        changes.
        """
        from django.utils.text import slugify

        when = self.earliest_session_at
        when_date = timezone.localtime(when).date() if when is not None else timezone.localdate()
        base = f"{slugify(self.title) or 'class'}-{when_date:%Y-%m-%d}"
        _save_with_unique_slug(self, base, exclude_pk=self.pk, save=lambda: self.save(update_fields=["slug"]))

    def duplicate(self) -> "ClassOffering":
        """Clone this offering as a fresh draft with a unique slug and title, from any status.

        The row's own columns come across with the new pk, the hero included; the gallery,
        the FAQ rows and every instructor are copied afterwards
        (:meth:`_copy_photos_and_faqs_from`), because a fresh pk has no related rows and a copy
        with an empty gallery cannot be submitted. Copying the instructors is what makes the
        copy a draft the instructor who clicked Duplicate owns (#816).

        The copy is a different class, so it is neither the source's legacy node (the unique
        ``legacy_cms_id`` would refuse the row for an imported class) nor already announced
        on Discord (``channel_announced_at``). An archived or cancelled source copies the
        same way: :meth:`_reset_lifecycle_for_clone` starts the copy as a plain draft. The class's
        chosen square photo comes across to the copy's new class (:meth:`_carry_square_from`, #1551).
        """
        source_pk = self.pk
        source_record = self.class_record
        base_slug = f"{self.slug}-copy"
        self.pk = None
        self.title = f"{self.title} (copy)"
        self._reset_lifecycle_for_clone()
        self.legacy_cms_id = ""
        # A copy is another class, so its save files it under a class of its own (#1260).
        self.class_record = None  # type: ignore[assignment]  # cleared so the save files the copy under a new class
        self.channel_announced_at = None
        _save_with_unique_slug(self, base_slug, exclude_pk=None, save=self.save)
        self._copy_photos_and_faqs_from(source_pk)
        self._carry_square_from(source_record, source_pk)
        return self

    def _carry_square_from(self, source_record: "ClassRecord", source_pk: int) -> None:
        """Give the copy's new class the best square photo the source's class had chosen (#1551).

        The square points at the copy's own gallery row holding the same file (the gallery copy shares
        storage keys), so it never reaches back into the source's gallery. A square cut from the banner
        stays a banner square only when this run is the one whose banner it was drawn on (the copy carries
        the same hero). A square cut from another run's photo or banner, which this copy does not have, is
        left unchosen, as a fresh class's is.
        """
        box = source_record.square_box
        if box is None:
            return
        chosen = source_record.square_photo
        if chosen is None:
            # A banner square was drawn on the newest run's banner; any other run's hero is another photo.
            banner_run = source_record.square_banner_run()
            if banner_run is None or banner_run.pk != source_pk:
                return
            photo = None
        elif chosen.class_offering_id != source_pk:
            return
        else:
            # The gallery copy above made a row with this very file, so a miss is a bug and raises.
            photo = ClassImage.objects.filter(class_offering=self, image=chosen.image.name).order_by("pk")[:1].get()
        record = self.class_record
        record.square_photo = photo
        record.square_crop_x, record.square_crop_y, record.square_crop_size = box
        record.save(update_fields=["square_photo", "square_crop_x", "square_crop_y", "square_crop_size", "updated_at"])

    def _reset_lifecycle_for_clone(self) -> None:
        """A clone starts as a fresh draft: no publish stamps and no cancel record ride along."""
        self.status = self.Status.DRAFT
        self.published_at = None
        self.approved_by = None
        self.cancelled_at = None
        self.cancelled_by = None
        self.cancellation_reason = ""
        # The listing does not carry over, or the clone would edit the source's event.
        self.eventbrite_event_id = ""
        self.eventbrite_ticket_class_id = ""
        self.eventbrite_sync_state = self.EventbriteSyncState.IDLE
        self.eventbrite_sync_error = ""
        self.eventbrite_synced_at = None
        # The photo was sent to the source's event, not the copy's.
        self.eventbrite_logo_image = ""
        # Published belongs to the source's event: kept, the copy's new event reads as taken down.
        self.eventbrite_published = False
        # The agreement is per class (#725): a copy starts off Eventbrite and asks for it again.
        self.eventbrite_enabled = False
        self.eventbrite_rules_agreed_by = None
        self.eventbrite_rules_agreed_at = None
        # The share link is this class's alone (#1433): a copy starts Private, and the unique
        # column would refuse the copy anyway.
        self.share_token = None

    def _copy_photos_and_faqs_from(self, source_pk: int) -> None:
        """Re-point the source's gallery and FAQ rows at this freshly saved clone, and copy its listings.

        The one place both clone paths copy what hangs off the row, so the two cannot drift.
        Sessions are deliberately not here: a run starts undated by design.

        The copied gallery rows carry the SAME storage key as the source's, exactly as the
        hero column already does. No file is read or written, and nothing here goes through
        ``ClassImage.save`` (no re-normalising, no orphan sweep) or ``clean`` (the source
        already sits under ``MAX_GALLERY_IMAGES``). Shared keys are why every gallery delete
        goes through ``core.files.delete_if_unreferenced``: the file leaves storage only once
        no row points at it.

        A FAQ row asking a locked question stays behind: the locked copy shows on every class.
        """
        ClassImage.objects.bulk_create(
            ClassImage(
                class_offering=self,
                image=image.image.name,
                alt_text=image.alt_text,
                sort_order=image.sort_order,
                focus_x=image.focus_x,
                focus_y=image.focus_y,
            )
            for image in ClassImage.objects.filter(class_offering_id=source_pk).order_by("sort_order", "created_at")
        )
        ClassFaq.objects.bulk_create(
            ClassFaq(class_offering=self, question=faq.question, answer=faq.answer, sort_order=faq.sort_order)
            for faq in ClassFaq.objects.filter(class_offering_id=source_pk).order_by("sort_order", "pk")
            if not is_locked_class_faq(faq.question)
        )
        # The options still offered (#1842); the class's own price and its texts are columns, already copied.
        ClassPriceOption.objects.bulk_create(
            ClassPriceOption(
                class_offering=self,
                name=option.name,
                price_cents=option.price_cents,
                people=option.people,
                included=option.included,
                sort_order=option.sort_order,
            )
            for option in ClassPriceOption.objects.filter(class_offering_id=source_pk, removed_at__isnull=True)
        )
        getattr(self, "_prefetched_objects_cache", {}).pop("price_options", None)
        # Every instructor comes across in the source's order (#686). A source with nobody listed
        # (six legacy runs carry no instructor) clones with nobody.
        source_instructors = [
            row.member for row in ClassInstructor.objects.filter(class_offering_id=source_pk).select_related("member")
        ]
        if source_instructors:
            self.set_instructors(source_instructors)
        # The extra Class Types it is listed under come across too (#1375), so a joint class's
        # new run shows under both guilds like the one it came from.
        self.also_listed_under.set(Category.objects.filter(also_listed_classes__pk=source_pk))

    def duplicate_as_new_run(self) -> "ClassOffering":
        """Clone as a fresh draft "run" of the SAME class on a new set of dates.

        Unlike :meth:`duplicate`, the title is kept verbatim so the new run shares
        this class's ``grouping_key`` and collapses into the same public catalog
        card — it becomes another date-set option rather than a separate class.
        The clone starts with no sessions (a new pk has no related rows yet) so
        the instructor/admin fills in fresh dates, and as a DRAFT so it isn't
        public until reviewed/published. The gallery and the FAQs do come across
        (:meth:`_copy_photos_and_faqs_from`): "keep everything else exactly as it
        was" is the promise on the Teach page. ``legacy_cms_id`` is cleared: a
        hand-added run is locally authored, not a synced legacy node, and the
        partial unique constraint would otherwise reject the duplicate.
        """
        source_pk = self.pk
        base_slug = f"{self.slug}-run"
        self.pk = None
        self._reset_lifecycle_for_clone()
        self.legacy_cms_id = ""
        _save_with_unique_slug(self, base_slug, exclude_pk=None, save=self.save)
        self._copy_photos_and_faqs_from(source_pk)
        return self

    def split_dates_into_runs(self, actor: "User | None") -> list["ClassOffering"]:
        """Turn every later date of a single class into its own published run (#823).

        Sign up belongs to the class, never to a date, so a single class carrying several dates
        sells one seat for all of them and leaves the catalog once its first date starts. This
        keeps the earliest session here and moves each later one onto a run cloned with
        :meth:`duplicate_as_new_run`, exactly what Run it again builds: the same title and
        ``grouping_key``, instructors, photos, FAQs, price and capacity. The session row itself
        moves; it is never recreated.

        The runs skip review and go live through :meth:`_stamp_published`. They arrive already
        stamped ``channel_announced_at`` (the source's stamp, or now when the source has not been
        posted yet), so #classes hears about the class once, from the source, and never per run.
        When the source's earliest date has already passed it is no longer bookable and will
        never be posted, so the earliest future run keeps the source's own stamp instead and
        carries the one post.

        Does nothing for a series, a flexible class, a class with one date or none, or a class
        anyone holds a seat on: moving dates off a class people signed up for would change what
        they bought.

        Args:
            actor: Who published, stamped on each run as on the source.

        Returns:
            The runs made, earliest date first; empty when nothing was split.
        """
        if not self.is_single or self.is_flexible:
            return []
        sessions = list(ClassSession.objects.filter(class_offering_id=self.pk).order_by("starts_at", "pk"))
        if len(sessions) < 2 or self.registrations.seat_holding().exists():
            return []
        now = timezone.now()
        announced_at = self.channel_announced_at or now
        # A class whose earliest date has passed is not bookable once it holds that date
        # alone, so the announcer would never post it. Its earliest future run then keeps the
        # class's own stamp instead, which leaves it as the one post #classes gets.
        herald = None
        if sessions[0].starts_at < now:
            herald = next((session for session in sessions[1:] if session.starts_at >= now), None)
        runs: list[ClassOffering] = []
        with transaction.atomic():
            for session in sessions[1:]:
                # ``duplicate_as_new_run`` turns the instance it runs on into the clone, so each
                # run is cut from a fresh copy of the source row, never from ``self``.
                run = type(self)._default_manager.get(pk=self.pk).duplicate_as_new_run()
                ClassSession.objects.filter(pk=session.pk).update(class_offering=run)
                run.channel_announced_at = self.channel_announced_at if session is herald else announced_at
                run._stamp_published(actor, also_save=["channel_announced_at"], off_activity_log=True)
                runs.append(run)
        # A composer that prefetched the sessions would otherwise still hold the moved rows.
        getattr(self, "_prefetched_objects_cache", {}).pop("sessions", None)
        return runs


class ClassInstructorManager(models.Manager["ClassInstructor"]):
    """Every read of a row brings its member in the same query.

    :attr:`ClassOffering.instructor_list` and every ``prefetch_related("instructor_rows")`` go
    through this, so naming the instructors of a page of cards never costs a query per card.
    """

    def get_queryset(self) -> models.QuerySet[ClassInstructor]:
        return super().get_queryset().select_related("member")


class ClassInstructor(models.Model):
    """One instructor of one class: a row of :attr:`ClassOffering.instructors` (#686).

    Its own row so the list has an order ("in the order added" is ``added_at``) and so the
    member side can PROTECT, as the payee column always has: a member who teaches a class
    cannot be deleted out from under it.
    """

    objects = ClassInstructorManager()

    class_offering = models.ForeignKey(
        ClassOffering,
        on_delete=models.CASCADE,
        related_name="instructor_rows",
        help_text="The class this member teaches.",
    )
    member = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="instructor_rows",
        help_text="The member who teaches it. PROTECT: a member on a class cannot be deleted.",
    )
    added_at = models.DateTimeField(
        default=timezone.now,
        help_text="When this member was added to the class; the list is in this order, the first is the payee.",
    )

    class Meta:
        ordering = ["added_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["class_offering", "member"], name="cls_instructor_once_per_class"),
        ]

    def __str__(self) -> str:
        return f"{self.member} teaches {self.class_offering}"


class ClassPriceOption(models.Model):
    """A price a class sells beside its own (#1842 part 2): "Two people, walnut frame", $150, for 2 people.

    A class with none sells at its own price. Taking one off sale stamps ``removed_at`` and never deletes
    the row, because signups point at it. A signup copies the name, price, people and what is included as
    it was bought (:meth:`Registration.take_choice`), so a later edit here changes nothing it agreed to.
    """

    class_offering = models.ForeignKey(
        ClassOffering, on_delete=models.CASCADE, related_name="price_options", help_text="The class that sells it."
    )
    name = models.CharField(max_length=80, help_text="What buyers pick, such as Two people, walnut frame.")
    price_cents = models.PositiveIntegerField(help_text="Its full price, before any sale or code.")
    people = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        help_text="How many people one signup covers; it takes that many of the class's places.",
    )
    included = models.TextField(blank=True, default="", help_text="What it includes, in the instructor's words.")
    sort_order = models.PositiveSmallIntegerField(default=0, help_text="Its place in the list, lowest first.")
    removed_at = models.DateTimeField(null=True, blank=True, help_text="When it was taken off sale; blank while sold.")
    created_at = models.DateTimeField(auto_now_add=True, help_text="When it was added.")

    class Meta:
        ordering = ["sort_order", "pk"]

    def __str__(self) -> str:
        return f"{self.name} (class {self.class_offering_id})"


class ClassApprovalQuerySet(models.QuerySet["ClassApproval"]):
    def pending(self) -> "ClassApprovalQuerySet":
        return self.filter(decision="")

    def for_offering(self, offering: "ClassOffering") -> "ClassApprovalQuerySet":
        return self.filter(class_offering=offering)

    def open_review_urls(self, urls: list[str]) -> set[str]:
        """Which of ``urls`` are review links to a gate still waiting on a decision (#894).

        The staff digest's still-open check for class review: a line queued for a gate that
        has since been decided, or deleted, drops out. One query for any number of links.
        """
        token_by_url = {url: ClassApproval.review_token_from_url(url) for url in urls}
        open_tokens = set(
            self.pending().filter(token__in=[t for t in token_by_url.values() if t]).values_list("token", flat=True)
        )
        return {url for url, token in token_by_url.items() if token in open_tokens}


class GuildMoveOptions(NamedTuple):
    """Where one person may move a pending class from its review page (#1804).

    ``guilds`` are the guilds they may move it into, name ordered; ``allows_no_guild`` whether
    they may also move it out to no guild (admins and Class Approvers only).
    """

    guilds: list["Guild"]
    allows_no_guild: bool


class ClassApproval(models.Model):
    """One reviewer gate on a ClassOffering submission.

    When an instructor calls ``ClassOffering.submit_for_review()``, one row is
    created for the class's one reviewer role (#1183): ``Role.GUILD_LEAD`` when the
    class's category is linked to a guild that has a lead, ``Role.ADMIN`` otherwise.
    An admin who approves a guilded class early adds an ``ADMIN`` row of their own.
    Each row gets a unique ``token`` so the emailed reviewer can act without a hub
    login.

    Rows start with ``decision = ""`` (still pending). Calling ``decide()``
    on a row records the decision and triggers the lifecycle hook on the
    offering (publish when any row is APPROVED; back to DRAFT when any reviewer
    requests changes or denies).
    """

    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        GUILD_LEAD = "guild_lead", "Guild Lead"

    class Decision(models.TextChoices):
        APPROVED = "approved", "Approved"
        CHANGES_REQUESTED = "changes_requested", "Changes Requested"
        DENIED = "denied", "Denied"

    class_offering = models.ForeignKey(
        "ClassOffering",
        on_delete=models.CASCADE,
        related_name="approvals",
        help_text="The class submission this review row gates.",
    )
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        help_text="Which reviewer gate this row represents.",
    )
    decision = models.CharField(
        max_length=20,
        choices=Decision.choices,
        blank=True,
        default="",
        help_text="Reviewer's verdict; empty means still pending.",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Authenticated user who recorded the decision, when known.",
    )
    notes = models.TextField(
        blank=True,
        help_text="Reviewer comments shown to the instructor.",
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        help_text="Random token used in the emailed /classes/review/<token>/ link.",
    )
    approved_schedule_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=(
            "Hash of the session schedule this row approved; lets a later submission tell whether "
            "the dates changed since. Stamped only when a guild lead approves; empty means never stamped."
        ),
    )
    opened_for_guild = models.ForeignKey(
        "membership.Guild",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="approvals_granted",
        help_text=(
            "The guild whose lead this gate was opened for, stamped when the row is created. A guild "
            "lead's authority comes from the guild that was asked, so this is fixed at the moment of "
            "asking and never moves; a class re-filed under another guild stops matching and that "
            "guild's lead is asked. Null on admin rows and on rows predating the field."
        ),
    )
    opened_for_lead = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=(
            "The guild's lead when this gate was opened, stamped when the row is created. The emailed "
            "link works signed out only while that person is still the guild's lead, so a link held by "
            "a replaced lead, or one whose account was deleted, decides nothing. Null on admin rows and "
            "on rows predating the field."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the review was requested.")
    decided_at = models.DateTimeField(null=True, blank=True, help_text="When the reviewer acted.")

    objects = ClassApprovalQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["class_offering", "role"]),
        ]

    def __str__(self) -> str:
        state = self.get_decision_display() if self.decision else "Pending"
        return f"{self.get_role_display()} review of {self.class_offering_id}: {state}"

    def save(self, *args, **kwargs) -> None:
        """Mint the token, and stamp a guild-lead gate with the guild it is being opened for.

        The guild is recorded at creation rather than at decision, because it records
        *whose* gate this is, and that is settled the moment the class is asked: the row is
        minted against a guild, and the review link goes to that guild's lead. The class's
        category is editable while the class sits PENDING, so reading the guild back at
        decision time would let an instructor re-point an open gate at another guild and
        collect a stranger's approval on its behalf. Stamped here, a re-filed class simply
        stops matching, and the new guild's lead is asked.

        ``_open_review_gate`` is the only site that mints one of these today, and
        ``_repoint_open_guild_lead_gate`` reaches it by a second route. It lives here rather
        than there so that a third route cannot forget it. A caller that passes an explicit
        guild is honoured rather than corrected; this fills a blank, it does not police one.
        """
        if not self.token:
            self.token = secrets.token_urlsafe(32)
        if self._state.adding and self.role == self.Role.GUILD_LEAD and self.opened_for_guild_id is None:
            self.opened_for_guild_id = self.class_offering.category.guild_id
        if self._state.adding and self.role == self.Role.GUILD_LEAD and self.opened_for_lead_id is None:
            guild = self.opened_for_guild
            self.opened_for_lead_id = guild.guild_lead_id if guild is not None else None
        super().save(*args, **kwargs)

    @property
    def review_path(self) -> str:
        """The tokenized review page, the link every request about this gate carries."""
        from django.urls import reverse

        return reverse("classes:class_review", kwargs={"token": self.token})

    @staticmethod
    def review_token_from_url(url: str) -> str | None:
        """The gate token in a review link (path or absolute), or ``None`` for any other link."""
        from urllib.parse import urlsplit

        from django.urls import Resolver404, resolve

        try:
            match = resolve(urlsplit(url).path)
        except Resolver404:
            return None
        if match.view_name != "classes:class_review":
            return None
        return str(match.kwargs["token"])

    @classmethod
    def mark_review_bells_read(cls, tokens: list[str]) -> int:
        """Mark read every unread bell entry pointing at these gates' review pages (#894).

        Called when a gate is decided, by anyone, so "A class needs your review" stops
        saying so. Bell rows store the review path as their link, and the token in it is
        unique to the gate. Returns how many entries were marked.
        """
        from django.urls import reverse

        from core.models import Notification

        paths = [reverse("classes:class_review", kwargs={"token": token}) for token in tokens]
        return Notification.objects.unread().filter(url__in=paths).update(read_at=timezone.now())

    @property
    def review_cycle_is_live(self) -> bool:
        """Whether this gate's review round is still the class's current one (#975).

        Live while the class is pending and this gate is undecided, or while the class is a
        draft this gate sent back (the newest bounce). A gate decided in a round that moved on,
        or any gate once the class is published, cancelled or archived, is spent: a review link
        used signed out reads and writes the class's messages only while it is live.
        """
        offering = self.class_offering
        if offering.status == ClassOffering.Status.PENDING:
            return not self.decision
        if offering.status == ClassOffering.Status.DRAFT and self.decision in _BOUNCE_DECISIONS:
            bounce = offering.latest_bounce_row
            return bounce is not None and bounce.pk == self.pk
        return False

    def may_be_decided_by(self, user: "AbstractBaseUser | AnonymousUser | None") -> bool:
        """Whether ``user`` may record this gate's decision from the tokenized review page (#816).

        Only a ``GUILD_LEAD`` gate is narrowed: a signed-in person must be the lead or a Class
        Reviewer of the guild the gate was opened for (:meth:`Guild.reviews_classes`, a class
        they teach included), or an admin, a superuser or a CMS Administrator. Nobody signed in is the emailed link working as it always has: the
        token is the credential, and leads use it from email without logging in. An ``ADMIN``
        gate is unchanged. A gate whose guild is gone (or a row from before
        ``opened_for_guild``) is read against the class's current guild, and with no guild at
        all there is nobody to compare against, so the token alone decides.
        """
        if self.role != self.Role.GUILD_LEAD or user is None or not user.is_authenticated:
            return True
        if getattr(user, "is_superuser", False):
            return True
        from membership.models import Member

        member = Member.objects.filter(user_id=user.pk).first()
        if member is None:
            return False
        if self._is_class_admin(member):
            return True
        guild = self.opened_for_guild or self.class_offering.category.guild
        if guild is None:
            return True
        return guild.reviews_classes(member)

    @property
    def closed_by_another_approval(self) -> bool:
        """Whether this gate was closed by someone else's approval, never decided on its own (#1804)."""
        return self.decided_by_id is None and (self.notes or "").startswith(AUTO_CLOSED_NOTE_PREFIX)

    @staticmethod
    def _is_class_admin(member: "Member") -> bool:
        """An admin or a CMS Administrator (Class Approver): who decides any class review."""
        from membership.models import AdminCapability, Member

        return member.fog_role == Member.FogRole.ADMIN or member.has_admin_capability(
            AdminCapability.Capability.CLASS_APPROVER
        )

    def guildless_decisions_for(self, user: "AbstractBaseUser | AnonymousUser | None") -> list[str] | None:
        """The decisions ``user`` may record when this is a guildless class's Admin gate, else None (#1804).

        The emailed link reaches every guild's reviewers, so the token alone only asks for
        changes (messages are the thread's, unchanged). Signed in, an admin, a superuser or a
        Class Approver may record any decision, and an approval publishes the class with no
        guild. A guild lead or Class Reviewer may only ask for changes here: to approve, they
        move the class into their guild and approve it on that guild's review page. Anyone else
        signed in may record nothing.
        """
        if self.role != self.Role.ADMIN or not self.class_offering.is_guildless:
            return None
        if user is None or not user.is_authenticated:
            return [self.Decision.CHANGES_REQUESTED]
        from membership.models import Member

        member = Member.objects.filter(user_id=user.pk).first()
        if getattr(user, "is_superuser", False) or (member is not None and self._is_class_admin(member)):
            return [self.Decision.APPROVED, self.Decision.CHANGES_REQUESTED, self.Decision.DENIED]
        if member is not None and ClassOffering.guilds_reviewed_by(member).exists():
            return [self.Decision.CHANGES_REQUESTED]
        return []

    def refuse_guildless_decision(self, decision: str, user: "User | None") -> None:
        """Raise ``ValidationError`` when ``user`` may not record ``decision`` here (#1804, :meth:`guildless_decisions_for`)."""
        decisions = self.guildless_decisions_for(user)
        if decisions is None or decision in decisions:
            return
        if user is None or not user.is_authenticated:
            raise ValidationError("Sign in to approve or decline this class.")
        if not decisions:
            raise ValidationError("Only guild leads, Class Reviewers and admins can review a class with no guild.")
        if decision == self.Decision.APPROVED:
            raise ValidationError("Move this class into your guild first, then approve it on its review page.")
        raise ValidationError("Only admins and Class Approvers can decline a class.")

    def decide(self, decision: str, user: "User | None" = None, notes: str = "") -> bool:
        """Record a reviewer decision and trigger the offering's lifecycle hook.

        Returns True when the decision was recorded, and False when it was a no-op: another
        decision got there first (a second approval racing the first, or a double click). The
        class and this gate are locked and read again inside the transaction, so of two
        approvals only one publishes, sends its email and writes its activity row (#1183).

        A guild lead gate is narrowed further here, because its approval publishes (#1183):
        it must still speak for the guild the class is filed under now, and the person
        deciding must still hold the authority it was sent to. Signed in, that is
        :meth:`may_be_decided_by`; signed out, the token was sent to the guild's lead of the
        day (``opened_for_lead``), so it decides only while that person still leads the
        guild. A refused decision raises ``ValidationError``, which the review page shows as a
        form error.

        Guards on the offering being PENDING *before* saving anything, so a
        decision can never publish a never-submitted DRAFT, re-publish an
        ARCHIVED class, overwrite ``approved_by``/``published_at`` on a
        PUBLISHED one, or bounce a live class back to DRAFT. This is the single
        choke point for every decision path (tokenized page, admin review page,
        quick-approve); the review view renders a friendly not-awaiting-review
        state before a user can ever reach this error.

        A guild lead's APPROVAL also stamps ``approved_schedule_fingerprint`` with the
        schedule they just signed off on, as a record of what they approved. No other role
        or decision stamps it: only a guild lead's approval is a statement about the dates.
        Since #1183 that approval publishes the class, so nothing reads the stamp to skip
        asking the lead again.

        The schedule is stamped here and the guild in ``save``, and the asymmetry is worth
        stating plainly rather than dressing up. The guild is *who had the authority to be
        asked*, settled when the gate opened and the link was sent, and nothing after that
        may move it. The schedule is *what was approved*, and this is the closest the code
        currently gets to that: it is the schedule at the moment of the POST, which is not
        the same thing as the schedule the reviewer read.

        Two gaps, both #446:

        * The page renders at one moment and the decision posts at another, and a PENDING
          class stays editable in between, so an instructor can retime between the two.
        * ``class_review`` renders ``upcoming_sessions`` only, while
          :attr:`ClassOffering.schedule_fingerprint` digests every session, so a past
          session is stamped and never shown.

        Recording what the reviewer actually saw means carrying the rendered fingerprint
        through the form and refusing a decision that no longer matches it. That is a real
        fix and it belongs with #446, not smuggled in here.
        """
        if decision not in {
            self.Decision.APPROVED,
            self.Decision.CHANGES_REQUESTED,
            self.Decision.DENIED,
        }:
            raise ValueError(f"Unknown decision: {decision!r}")
        if self.class_offering.status != ClassOffering.Status.PENDING:
            raise ValueError(f"Only pending classes can accept review decisions; got {self.class_offering.status}.")
        from django.core.exceptions import ValidationError

        if self.role == self.Role.GUILD_LEAD:
            refusal = self._lead_authority_refusal(user)
            if refusal:
                raise ValidationError(refusal)
        if decision == self.Decision.APPROVED and not self.class_offering.is_ready:
            # Any approval is the publishing decision (#1183), the guild lead's included.
            # Refuse BEFORE saving the row so an unready class never strands an APPROVED
            # row on a class that stays PENDING; the reviewer sees the failing items as a
            # form error.
            raise ValidationError(self.class_offering.readiness_error("publish"))
        if decision == self.Decision.APPROVED:
            # Refused here, before this row changes, for the same reason (#1952); publish asks again under the lock.
            self.class_offering.ensure_room_free()
        self.decision = decision
        self.decided_by = user
        self.notes = notes
        self.decided_at = timezone.now()
        update_fields = ["decision", "decided_by", "notes", "decided_at"]
        if (
            decision == self.Decision.APPROVED
            and self.role == self.Role.GUILD_LEAD
            and self.opened_for_guild_id == self.class_offering.category.guild_id
        ):
            self.approved_schedule_fingerprint = self.class_offering.schedule_fingerprint
            update_fields.append("approved_schedule_fingerprint")
        # One transaction: a publish that fails (the date split, #823) leaves this gate
        # undecided and the class PENDING, never an APPROVED row on an unpublished class.
        with transaction.atomic():
            self.class_offering.lock_room()
            # Lock the class, then read it and this gate again: a decision that lost the race
            # finds the class no longer pending, or this gate already decided, and does nothing.
            current_status = (
                ClassOffering.objects.select_for_update()
                .filter(pk=self.class_offering_id)
                .values_list("status", flat=True)
                .first()
            )
            already_decided = ClassApproval.objects.filter(pk=self.pk).exclude(decision="").exists()
            if current_status != ClassOffering.Status.PENDING or already_decided:
                self.refresh_from_db()
                return False
            self.save(update_fields=update_fields)
            # The note stays here as the decision's record, and is also the reviewer's message
            # on the class's thread, which outlives this row (a resubmit deletes a bounced one).
            # The decision email carries it, so it is written, never posted: one notice.
            self.class_offering.write_message(author=user, body=notes, created_at=self.decided_at)
            self.class_offering.on_review_decision_recorded(self)
            # Decided, so the bell entries asking for this decision stop asking (#894).
            ClassApproval.mark_review_bells_read([self.token])
        return True

    @property
    def decider(self) -> "User | None":
        """Who made this decision: the signed-in reviewer, or the guild lead the emailed link was sent to.

        A decision from the link signed out records no ``decided_by``, but the link decides only
        while ``opened_for_lead`` still leads the guild (:meth:`_lead_authority_refusal`), so that
        lead is who used it.
        """
        if self.decided_by is not None:
            return self.decided_by
        if self.role == self.Role.GUILD_LEAD and self.opened_for_lead is not None:
            return self.opened_for_lead.user
        return None

    def _lead_authority_refusal(self, user: "User | None") -> str:
        """Why this guild lead gate may not be decided by ``user`` now, or "" when it may (#1183)."""
        if self.opened_for_guild_id != self.class_offering.category.guild_id:
            return "This review was for another guild. The class has moved, and its new guild was asked instead."
        if user is not None and user.is_authenticated:
            if not self.may_be_decided_by(user):
                return "Only the guild lead and the staff they mark as Class Reviewers can decide this class."
            return ""
        guild = self.opened_for_guild
        if self.opened_for_lead_id is None or guild is None or guild.guild_lead_id != self.opened_for_lead_id:
            return "This review link is from a past guild lead. Sign in to review the class."
        return ""


class ClassMessage(ThreadMessage):
    """One message on a :class:`ClassOffering`'s thread, between its instructors and its reviewers.

    The instructor side is every instructor of the class (#686, all equal); the reviewer side
    is everyone else who may write here (:meth:`ClassOffering.message_side`): the class's
    reviewers, the CMS Administrators and admins. A message is the instructor side's when its
    author teaches the class, so the side follows who teaches it now. A message with no author
    (a decision made from a review link signed out, a note carried over) signs as the reviewer.

    The thread hangs off the class, never off a :class:`ClassApproval`, so it survives the
    bounced rows a resubmit deletes: it is the durable record of the review conversation.
    """

    STAFF_SIGNATURE: ClassVar[str] = "Reviewer"
    THREAD_KIND: ClassVar[str] = "class"
    NOTICE_PERIOD: ClassVar[str] = "class-message-{pk}"

    class_offering = models.ForeignKey(
        ClassOffering,
        on_delete=models.CASCADE,
        related_name="messages",
        help_text="The class this message is on.",
    )

    class Meta(ThreadMessage.Meta):
        pass

    def __str__(self) -> str:
        return f"Message {self.pk} on class {self.class_offering_id}"

    @property
    def member_user_ids(self) -> set[int]:
        """The instructor side's accounts: every instructor of the class (#686, all equal)."""
        return self.class_offering.instructor_user_ids()

    @property
    def member_side_name(self) -> str:
        """An instructor's message signs with that instructor's own name."""
        from membership.names import user_display_name

        return user_display_name(self.author) if self.author is not None else ""

    def _tell_member_side(self) -> bool:
        """A reviewer's message: tell every instructor of the class but the author."""
        instructors = [
            member for member in self.class_offering.instructor_list if member.user_id not in {None, self.author_id}
        ]
        if not instructors:
            return False
        from core.events.registry import CLASS_MESSAGE_TO_INSTRUCTORS

        self._emit(CLASS_MESSAGE_TO_INSTRUCTORS, context={"instructors": instructors})
        return True

    def reviewer_recipient_ids(self) -> set[int]:
        """Who an instructor's message reaches: the class's reviewers, plus reviewer side writers, minus the author.

        The reviewers are :meth:`ClassOffering.reviewer_user_ids` (the first gate's audience).
        Anyone else who has written here from the reviewer side (an admin, a CMS Administrator
        on a guild-led class) hears the answer to what they wrote, while they still have that
        side (:meth:`ClassOffering.message_side`): someone who no longer reviews hears nothing more.
        """
        offering = self.class_offering
        audience = offering.reviewer_user_ids()
        writer_ids = {
            message.author_id
            for message in offering.messages.exclude(pk=self.pk).select_related("author")
            if message.author_id is not None and message.author_id not in audience and message.is_from_staff
        }
        from django.contrib.auth import get_user_model

        writers = {
            user.pk
            for user in get_user_model().objects.filter(pk__in=writer_ids)
            if offering.message_side(user) == ClassOffering.MESSAGE_SIDE_REVIEWER
        }
        return (audience | writers) - {self.author_id}

    def _tell_staff_side(self) -> bool:
        """An instructor's message: tell :meth:`reviewer_recipient_ids`."""
        offering = self.class_offering
        recipient_ids = self.reviewer_recipient_ids()
        if not recipient_ids:
            return False
        from core.events.registry import CLASS_MESSAGE_TO_REVIEWERS

        # The event's resolver still runs on the guild, then recipient_user_ids replaces its people.
        self._emit(
            CLASS_MESSAGE_TO_REVIEWERS,
            context={"guild": offering.message_review_guild},
            recipient_user_ids=recipient_ids,
        )
        return True

    def _emit(self, key: str, *, context: dict[str, Any], recipient_user_ids: set[int] | None = None) -> None:
        """Emit one message notice, linking the stable messages path (it lands each reader on their page)."""
        from classes.emails import _absolute_url
        from core.events.emit import emit

        offering = self.class_offering
        emit(
            key,
            actor=self.author,
            target=offering,
            context={
                **context,
                "author_name": self.author_name,
                "class_title": offering.title,
                "message_body": self.body,
                "messages_url": _absolute_url(offering.messages_path),
            },
            url=offering.messages_path,
            period=self.notice_period,
            recipient_user_ids=recipient_user_ids,
        )

    def told_sentence(self) -> str:
        if not self.notified:
            return ""
        offering = self.class_offering
        if self.is_from_staff:
            names = [
                member.staff_label
                for member in offering.instructor_list
                if member.user_id not in {None, self.author_id}
            ]
            joined = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
            return f" {joined} {'was' if len(names) == 1 else 'were'} notified."
        label = offering.reviewers_label
        return f" {label[0].upper()}{label[1:]} were notified."


class ClassMessagePhoto(ThreadPhoto):
    """One photo posted with a :class:`ClassMessage`."""

    message = models.ForeignKey(
        ClassMessage,
        on_delete=models.CASCADE,
        related_name="photos",
        help_text="The message this photo was posted with.",
    )
    image = models.ImageField(
        upload_to="class-messages/%Y/%m/", help_text="The uploaded photo, on the default storage."
    )

    class Meta(ThreadPhoto.Meta):
        pass

    def __str__(self) -> str:
        return f"Photo {self.pk} on class message {self.message_id}"


class ClassImage(models.Model):
    """Additional gallery image for a class.

    The ClassOffering.image field remains the single hero/banner; rows here
    are the extra gallery shots shown below the hero on the public detail
    page. Ordering uses sort_order then created_at so instructors can drag
    images around without rewriting timestamps.
    """

    class_offering = models.ForeignKey(
        ClassOffering,
        on_delete=models.CASCADE,
        related_name="gallery_images",
        help_text="Parent class offering.",
    )
    image = models.ImageField(
        upload_to="classes/images/",
        validators=[validate_image_size],
        help_text="Additional class photo.",
    )
    alt_text = models.CharField(
        max_length=255,
        blank=True,
        help_text="Short description of the image for accessibility.",
    )
    sort_order = models.PositiveIntegerField(default=0, help_text="Ascending; lower shows first.")
    legacy_source_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        help_text=(
            "The classes.pastlives.space file this row was imported from, or blank for an upload. "
            "The nightly gallery import skips a file its class already holds under this URL."
        ),
    )
    # Where the 16:9 gallery frame and its thumbnail crop this photo. Null on both is the
    # centre, which is what every photo had before the instructor could choose.
    focus_x = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(100)],
        help_text="Horizontal focal point for the gallery frame, 0 to 100. Null is the centre.",
    )
    focus_y = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(100)],
        help_text="Vertical focal point for the gallery frame, 0 to 100. Null is the centre.",
    )
    eventbrite_image_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "The Eventbrite media ID of this photo once it was uploaded for the class's Eventbrite listing. "
            "Blank until then; later syncs reuse it instead of uploading again."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(
                fields=["legacy_source_url"],
                condition=models.Q(legacy_source_url__gt=""),
                name="ix_classimage_legacy_src",
            ),
        ]

    def __str__(self) -> str:
        return f"Image #{self.pk} for {self.class_offering.title}"

    @property
    def object_position(self) -> str:
        """CSS ``object-position`` for the gallery frame and its thumbnail: the focal point, or the centre."""
        if self.focus_x is None or self.focus_y is None:
            return "50% 50%"
        return f"{self.focus_x}% {self.focus_y}%"

    def set_focus(self, point: tuple[int, int] | None) -> None:
        """Store the focal point the composer's Set focus tool chose, or clear it back to the centre.

        Args:
            point: ``(x, y)`` percentages, already checked to lie in 0 to 100, or None to reset.
        """
        self.focus_x, self.focus_y = point if point is not None else (None, None)
        self.save(update_fields=["focus_x", "focus_y"])

    def remember_eventbrite_image(self, media_id: str) -> None:
        """Store the Eventbrite media ID this photo was uploaded as, so no later sync uploads it again.

        A bare UPDATE: :meth:`save` would re-run the image normalising and orphan sweep for a
        column that has nothing to do with the file.
        """
        self.eventbrite_image_id = media_id
        type(self).objects.filter(pk=self.pk).update(eventbrite_image_id=media_id)

    def clean(self) -> None:
        from django.core.exceptions import ValidationError

        super().clean()
        existing = ClassImage.objects.filter(class_offering=self.class_offering)
        if self.pk:
            existing = existing.exclude(pk=self.pk)
        if existing.count() >= MAX_GALLERY_IMAGES:
            raise ValidationError(f"A class can have at most {MAX_GALLERY_IMAGES} images.")

    def save(self, *args, **kwargs) -> None:
        from django.conf import settings

        delete_orphan_on_replace(self, "image")
        normalize_field_if_uploaded(self, "image", settings.IMAGE_MAX_LONG_EDGE_GALLERY)
        super().save(*args, **kwargs)


# Shown on every class page (see ClassOffering.display_faqs) as site policy, not
# per-class copy: the building is locked, so every student needs the arrival drill.
ARRIVAL_CLASS_FAQ: dict = {
    "question": "What do I do once I arrive at Past Lives?",
    "answer": (
        "Our building is secure, and our doors are locked. The instructor will meet you at the "
        "front door to let you in 10 min. before your scheduled class time. If you don't see "
        "anyone, please knock!"
    ),
}

# Site policy shown first on every class page and on Eventbrite, the same for every class
# (Felix, 2026-10-09). The copy lives here only: the FAQ editor shows these read only and
# refuses a row asking one of them (``is_locked_class_faq``), for admins too.
LOCKED_CLASS_FAQS: list[dict] = [
    {
        "question": "What's your cancellation policy?",
        "answer": (
            "We know plans change, but late cancellations and no-shows leave empty seats that could've "
            "gone to someone on the waitlist, and instructors still prep materials and hold space for "
            "every registered student. Here's how we handle it:\n\n"
            "Canceling with 48+ hours' notice: No fee. Please cancel by emailing classes@pastlives.space "
            "as early as possible so we can offer your spot to someone on the waitlist.\n\n"
            "Canceling with less than 48 hours' notice, or no-shows: We do not offer refunds for late "
            "cancellations and no-shows.\n\n"
            "Emergencies: We understand things come up. Emergency exceptions are handled case-by-case. "
            "Please reach out to us directly, and we'll work with you.\n\n"
            "How to cancel: Email classes@pastlives.space"
        ),
    },
    {
        "question": "Is the space accessible?",
        "answer": (
            "We have a ramp to reach our first floor, but please note that Past Lives Makerspace is not "
            "currently ADA accessible, and we do not have ADA accessible restrooms at this time. If you "
            "have questions about accessing a specific class or space, please reach out to us at "
            "studios@pastlives.space and we'll do our best to help."
        ),
    },
]

# Site-wide starting-point FAQs shown on every class page until the class saves its own
# ClassFaq rows. The class edit form seeds these as editable rows, so instructors can
# reword them or add more; answers are plain text (urlize turns the email into a link).
DEFAULT_CLASS_FAQS: list[dict] = [
    {
        "question": "Do I need any prior experience or skill level?",
        "answer": (
            "Generally, no! Our classes are designed for all skill levels, from complete beginners to "
            "those looking to refine existing techniques. Each class description will note if any prior "
            "experience is recommended."
        ),
    },
]


# Curly single quotes typed by phones and word processors, read as the straight one.
_FAQ_APOSTROPHES = str.maketrans({"\u2018": "'", "\u2019": "'"})


def _faq_key(question: str) -> str:
    """A question as the locked check compares it, so a lookalike cannot slip past.

    NFKC folds compatibility characters (a no-break space becomes a space), curly
    apostrophes become straight, every run of whitespace becomes one space, case is
    folded, and a trailing question mark is dropped. Migration 0086 freezes a copy.
    """
    text = unicodedata.normalize("NFKC", question).translate(_FAQ_APOSTROPHES)
    return " ".join(text.split()).casefold().rstrip("?").rstrip()


_LOCKED_FAQ_KEYS = frozenset(_faq_key(faq["question"]) for faq in LOCKED_CLASS_FAQS)


def is_locked_class_faq(question: str) -> bool:
    """Whether ``question`` asks one of the ``LOCKED_CLASS_FAQS``, as ``_faq_key`` compares them."""
    return _faq_key(question) in _LOCKED_FAQ_KEYS


class ClassFaq(models.Model):
    """A question/answer pair shown in the public class page's Questions section.

    While a class has no rows, the page falls back to ``DEFAULT_CLASS_FAQS``; the first
    save from the class edit form materializes those defaults as rows, so from then on
    the class fully owns its own list. Deleting every row returns it to the defaults.
    The ``LOCKED_CLASS_FAQS`` are never rows: they show on every class from code.
    """

    class_offering = models.ForeignKey(
        ClassOffering,
        on_delete=models.CASCADE,
        related_name="faqs",
        help_text="Parent class offering.",
    )
    question = models.CharField(max_length=500, help_text="The question.")
    answer = models.TextField(help_text="The answer (plain text; URLs and emails become links).")
    sort_order = models.PositiveIntegerField(default=0, help_text="Ascending; lower shows first.")

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self) -> str:
        return self.question


class ClassSessionQuerySet(models.QuerySet["ClassSession"]):
    def public(self) -> "ClassSessionQuerySet":
        """Sessions whose offering is publicly visible (published + non-private + demo gate).

        The date-free half of :meth:`upcoming_public`, extracted so a caller that needs a
        *window* rather than the future (the signage month calendar dots elapsed days too)
        reuses the same visibility gate instead of duplicating it.
        """
        from core.models import SiteConfiguration

        qs = self.filter(
            class_offering__status="published",
            class_offering__is_private=False,
        )
        if not SiteConfiguration.load().display_demo_classes:
            qs = qs.exclude(class_offering__slug__startswith="demo-")
        return qs

    def upcoming_public(self) -> "ClassSessionQuerySet":
        """Future sessions whose offering is publicly visible (published + non-private).

        Mirrors ``ClassOfferingQuerySet.public()`` across the FK (``status="published"``,
        ``is_private=False``) rather than ``bookable()``: a part-started series is no
        longer *bookable* as a whole, but its still-future sessions remain real,
        dated, purchasable inventory and should be counted.

        The ``display_demo_classes`` gate is mirrored here too — this is a second
        member-facing choke-point (the Discord #calendar digest reads it), so demo
        (``demo-`` slug) sessions stay hidden unless that site setting is on, exactly
        like ``ClassOfferingQuerySet.public()``. That whole gate now lives in
        :meth:`public`; this is only the future-only half.
        """
        return self.public().filter(starts_at__gte=timezone.now())

    def public_between(self, start: datetime, end: datetime) -> "ClassSessionQuerySet":
        """Public sessions starting inside ``[start, end]`` — past ones included.

        Args:
            start: Inclusive lower bound on ``starts_at`` (timezone-aware).
            end: Inclusive upper bound on ``starts_at`` (timezone-aware).

        Returns:
            The publicly visible sessions in that window, elapsed ones and all.
        """
        return self.public().filter(starts_at__gte=start, starts_at__lte=end)

    def pushed(self) -> "ClassSessionQuerySet":
        """Sessions plfog has pushed to Google Calendar (#1512): their iCal echo must be skipped, as an event's is."""
        return self.exclude(google_ical_uid="")

    def for_google_calendar(self) -> "ClassSessionQuerySet":
        """Sessions whose class belongs on the Public Google Calendar at all (#1512).

        :meth:`public`, with demo classes always out, the way Eventbrite keeps them out
        (:attr:`ClassOffering.wants_eventbrite_listing`): a copy on the real public calendar
        members subscribe to is hard to take back.
        """
        return self.public().exclude(class_offering__slug__startswith=DEMO_SLUG_PREFIX)

    def on_google_calendar(self, now: datetime) -> "ClassSessionQuerySet":
        """The sessions that are one Google event each right now (#1512).

        Listed (:meth:`for_google_calendar`), not yet over, and starting within
        :data:`GOOGLE_CALENDAR_HORIZON`. Sold out classes stay: capacity is no part of it.
        """
        return self.for_google_calendar().filter(ends_at__gte=now, starts_at__lte=now + GOOGLE_CALENDAR_HORIZON)

    def keeps_google_copy(self, now: datetime) -> "ClassSessionQuerySet":
        """The sessions whose Google copy stays (#1512).

        :meth:`on_google_calendar` plus the ended sessions of a class still listed, which keep
        their copy as history the way events do, brought up to date when the date itself is
        corrected (#1524). A pushed session outside this set (its class
        unpublished, cancelled, archived or private, or its date moved past the horizon) loses
        its copy on the next reconcile.
        """
        return self.for_google_calendar().filter(starts_at__lte=now + GOOGLE_CALENDAR_HORIZON)


class ClassSession(models.Model):
    class SyncState(models.TextChoices):
        """Where this session's Google Calendar copy stands (#1512); the values ``CommunityEvent.SyncState`` uses."""

        IDLE = "idle", "Not synced"  # nothing pushed yet, or the copy was removed
        PENDING = "pending", "Pending"  # waiting for sync to be on and a Public calendar linked
        SYNCED = "synced", "Synced"  # pushed to Google successfully
        FAILED = "failed", "Failed"  # the last push or delete errored; the daily reconcile tries again

    #: The columns :meth:`push_to_google` and :meth:`remove_from_google` write, through a queryset update.
    GOOGLE_SYNC_FIELDS: ClassVar[tuple[str, ...]] = (
        "google_event_id",
        "google_calendar_id",
        "google_ical_uid",
        "google_payload_hash",
        "sync_state",
        "sync_error",
        "synced_at",
    )

    class_offering = models.ForeignKey(
        ClassOffering,
        on_delete=models.CASCADE,
        related_name="sessions",
        help_text="Parent class offering.",
    )
    starts_at = models.DateTimeField(help_text="Start (timezone-aware).")
    ends_at = models.DateTimeField(help_text="End (timezone-aware).")
    sort_order = models.PositiveIntegerField(default=0, help_text="Display order within a class.")

    # --- Google Calendar sync (#1512) ------------------------------------------
    google_event_id = models.CharField(
        max_length=1024,
        blank=True,
        default="",
        help_text="The Google Calendar event id returned when plfog pushed this date to the Public calendar. Blank until pushed.",
    )
    google_calendar_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Which Google calendar this date was pushed to, so a later update or delete targets the right one.",
    )
    google_ical_uid = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text=(
            "The pushed event's iCal UID, written just before the insert so the daily feed read skips the "
            "echoed copy even when the insert's answer was lost."
        ),
    )
    google_payload_hash = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="SHA-256 of the Google event body last sent successfully, so the daily reconcile skips an unchanged date.",
    )
    sync_state = models.CharField(
        max_length=12,
        choices=SyncState.choices,
        default=SyncState.IDLE,
        help_text="Google Calendar sync status for this date.",
    )
    sync_error = models.TextField(
        blank=True,
        default="",
        help_text="Why the last Google push failed, or why it is still pending (sync off, no Public calendar linked). Blank when synced.",
    )
    synced_at = models.DateTimeField(null=True, blank=True, help_text="When this date last synced to Google.")

    objects = ClassSessionQuerySet.as_manager()

    class Meta:
        ordering = ["starts_at"]
        constraints = [CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="session_ends_after_starts")]
        indexes = [
            models.Index(
                fields=["google_ical_uid"], name="classsession_gcal_uid_idx", condition=~Q(google_ical_uid="")
            ),
        ]

    def __str__(self) -> str:
        return f"{self.class_offering.title} — {self.starts_at:%Y-%m-%d}"

    #: The dates as they were loaded from the database, so :meth:`save` can tell a moved date from a
    #: save that left the dates alone (#1512). Set by :meth:`from_db` and after every save.
    _loaded_dates: tuple[datetime | None, datetime | None]

    @classmethod
    def from_db(cls, db: str | None, field_names: Collection[str], values: Collection[Any], **kwargs: Any) -> Self:
        """Load, remembering the dates as loaded (#1512); a deferred date reads None and is read back on save.

        ``kwargs`` carries whatever keyword a newer Django adds (``fetch_mode``) straight through.
        """
        instance = super().from_db(db, field_names, values, **kwargs)
        instance._loaded_dates = (instance.__dict__.get("starts_at"), instance.__dict__.get("ends_at"))
        return instance

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save, recompute the class's state (#1260) and, for a new or moved date, queue its Google reconcile (#1512)."""
        dates_changed = self._dates_changed(kwargs.get("update_fields"))
        super().save(*args, **kwargs)
        self._loaded_dates = (self.starts_at, self.ends_at)
        self.refresh_class_state()
        if dates_changed:
            self.queue_google_calendar_sync()

    def refresh_class_state(self) -> None:
        """Recompute the state of the class this session's run belongs to, when it has one."""
        record = ClassRecord.objects.filter(runs__pk=self.class_offering_id).first()
        if record is not None:
            record.refresh_state()

    # --- Google Calendar sync (delegates to core.integrations, #1512) ----------

    def _dates_changed(self, update_fields: Iterable[str] | None) -> bool:
        """Whether this save puts the date somewhere else on Google (#1512).

        True for a new row, and for ``starts_at`` or ``ends_at`` written and different from what
        was loaded. A save with ``update_fields`` that leaves both out writes neither, however
        the instance reads. A row whose dates were deferred when loaded reads them back here.
        """
        if self._state.adding:
            return True
        if update_fields is not None and not {"starts_at", "ends_at"} & set(update_fields):
            return False
        loaded = getattr(self, "_loaded_dates", (None, None))
        if None in loaded:
            loaded = type(self).objects.filter(pk=self.pk).values_list("starts_at", "ends_at").first() or (None, None)
        return loaded != (self.starts_at, self.ends_at)

    def queue_google_calendar_sync(self) -> None:
        """Queue the class's Google Calendar reconcile once this save commits (#1512).

        For a published class only: a draft's dates go nowhere, so the composer's autosaves
        queue nothing. :meth:`save` calls this for a new or moved date alone; a save that leaves
        the dates as they were changes nothing on Google and queues nothing. The task reads the
        class fresh and decides per date.
        """
        if self.class_offering.status != ClassOffering.Status.PUBLISHED:
            return
        from classes.tasks import sync_class_google_events
        from core.tasks import enqueue_on_commit

        enqueue_on_commit(sync_class_google_events, self.class_offering_id)

    @property
    def own_google_uid(self) -> str:
        """The iCal UID plfog gives this date's Google copy (#1512), known before the insert is made."""
        return f"plfog-session-{self.pk}@pastlives.space"

    def claim_google_uid(self) -> str:
        """Write :attr:`own_google_uid` to the row before the insert call and return it (#1512).

        The UID is on the row before Google answers, so a crash between the call and the save
        leaves an echo the feed read still skips, instead of a copy nothing recognizes.
        """
        uid = self.own_google_uid
        self.google_ical_uid = uid
        type(self).objects.filter(pk=self.pk).update(google_ical_uid=uid)
        return uid

    def push_to_google(self, *, client: "GoogleCalendarClient | None" = None) -> None:
        """Push this date to the Public Google Calendar and persist the sync fields (#1512).

        Best-effort, like :meth:`CommunityEvent.push_to_google`: the service records PENDING or
        FAILED instead of raising. The fields are written through a queryset update, never
        :meth:`save`, so the save hook does not queue the reconcile that is running.
        """
        from core.integrations.google_calendar import push_class_session

        push_class_session(self, client=client)
        self._write_google_sync()

    def remove_from_google(self, *, client: "GoogleCalendarClient | None" = None) -> bool:
        """Delete this date's Google copy and clear its ids (#1512).

        Returns:
            True when nothing of it is left on Google (deleted, already gone, or never pushed);
            False when the delete failed (FAILED and the reason recorded) or sync is off (the
            ids stay, so the next reconcile removes the copy once sync is back).
        """
        from core.integrations.google_calendar import remove_class_session_copy

        if remove_class_session_copy(self, client=client):
            self.google_event_id = ""
            self.google_calendar_id = ""
            self.google_ical_uid = ""
            self.google_payload_hash = ""
            self.sync_state = self.SyncState.IDLE
            self.sync_error = ""
            self.synced_at = None
            self._write_google_sync()
            return True
        self._write_google_sync()
        return False

    def _write_google_sync(self) -> None:
        """Persist the Google sync columns as they stand in memory, without :meth:`save`."""
        type(self).objects.filter(pk=self.pk).update(
            **{field: getattr(self, field) for field in self.GOOGLE_SYNC_FIELDS}
        )


#: What an admin reads in a personal code's description (#1065). The backfill migration writes
#: its own wording, so its reverse can tell the codes it made from ones made at a grant.
PERSONAL_CODE_DESCRIPTION = "Personal instructor code: works on every class this instructor teaches."

#: How many codes ``ensure_personal_for`` tries when other writers keep taking the one it picked.
PERSONAL_CODE_ATTEMPTS = 5

#: The first name a personal code falls back to when a name has no letter to use.
PERSONAL_CODE_FALLBACK_STEM = "TEACH"

#: The first name and the last name are cut to these lengths, so the letters added on a
#: collision and a three digit percent still fit in ``code`` (20 + 14 + 3 + 3 = 40).
PERSONAL_CODE_STEM_MAX = 20
PERSONAL_CODE_SURNAME_MAX = 14


def _code_letters(word: str) -> str:
    """``word`` in capitals with accents folded ("José" reads JOSE) and everything but A to Z dropped."""
    folded = unicodedata.normalize("NFKD", word).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z]", "", folded).upper()


def personal_code_stem(name: str) -> str:
    """The front of a personal code (#1065): the first word of ``name``, capital letters only.

    Digits are dropped too, so the only digits in a personal code are the percent at its end.
    A name with no letter left reads :data:`PERSONAL_CODE_FALLBACK_STEM`.
    """
    words = name.split()
    return _code_letters(words[0] if words else "")[:PERSONAL_CODE_STEM_MAX] or PERSONAL_CODE_FALLBACK_STEM


def personal_code_surname(greeting_name: str, full_legal_name: str) -> str:
    """The last name a colliding personal code borrows letters from (#1065), capital letters only.

    The last word of ``greeting_name`` when it has more than one word, since the first name comes
    from there too; otherwise the last word of ``full_legal_name`` (a one word preferred name
    pairs with the legal surname). Empty when neither has a second word.
    """
    for name in (greeting_name, full_legal_name):
        words = name.split()
        if len(words) > 1:
            return _code_letters(words[-1])[:PERSONAL_CODE_SURNAME_MAX]
    return ""


def personal_code_candidates(greeting_name: str, full_legal_name: str, pct: int) -> Iterator[str]:
    """Every personal code to try, in order (#1065); digits only ever end it, as the percent.

    FIRST plus the percent (JACQUELINE10); then one more letter of the last name at a time
    (JACQUELINEF10, JACQUELINEFI10, ...); once the last name runs out, or when there is none,
    A, B, ... Z, AA, AB, ... before the percent (JACQUELINEFINGERA10).
    """
    stem = personal_code_stem(greeting_name)
    surname = personal_code_surname(greeting_name, full_legal_name)
    yield f"{stem}{pct}"
    for end in range(1, len(surname) + 1):
        yield f"{stem}{surname[:end]}{pct}"
    length = 1
    while True:
        for letters in itertools.product(string.ascii_uppercase, repeat=length):
            yield f"{stem}{surname}{''.join(letters)}{pct}"
        length += 1


def oldest_live_instructor_code(codes: "DiscountCodeQuerySet", member: "Member") -> "DiscountCode | None":
    """The code :meth:`DiscountCodeQuerySet.ensure_personal_for` adopts (#1065): ``member``'s oldest live instructor code.

    A plain function rather than a queryset method so the race specs can make a real competing
    write at the moment the adoption is picked, the way they do through
    :func:`personal_code_candidates`.
    """
    return codes.live().filter(instructor=member).order_by("created_at", "pk").first()


class DiscountCodeQuerySet(models.QuerySet["DiscountCode"]):
    def everywhere(self) -> "DiscountCodeQuerySet":
        """The codes with no scope at all: neither a class nor an instructor, so every class honours them (#764)."""
        return self.filter(class_offering__isnull=True, instructor__isnull=True)

    def scoped_to(self, offering: "ClassOffering") -> "DiscountCodeQuerySet":
        """The codes aimed at ``offering`` in particular: its own and its instructors', never the site wide ones (#764).

        A code aimed at an instructor's classes reaches every class they are listed on (#686). A
        class with nobody listed (a legacy import) has an empty instructor leg: ``__in`` an empty
        set matches nothing, so a null never matches every instructor-null row.
        """
        scopes = Q(class_offering=offering) | Q(instructor__in=offering.instructor_rows.values("member_id"))
        return self.filter(scopes)

    def honoured_on(self, offering: "ClassOffering") -> "DiscountCodeQuerySet":
        """Every code a registrant may use on ``offering``: the site wide ones plus :meth:`scoped_to` (#764)."""
        scopes = (
            Q(class_offering__isnull=True, instructor__isnull=True)
            | Q(class_offering=offering)
            | Q(instructor__in=offering.instructor_rows.values("member_id"))
        )
        return self.filter(scopes)

    def live(self) -> "DiscountCodeQuerySet":
        """Active and approved: the codes an instructor is ever shown as working (#1065).

        The date window and the use cap stay with :meth:`DiscountCode.is_currently_valid` at
        redemption, as :meth:`site_wide_live` explains.
        """
        return self.filter(is_active=True, is_approved=True)

    def runs_each_works_on(self, runs: "Iterable[ClassOffering]") -> dict[int, list["ClassOffering"]]:
        """:meth:`scoped_to` turned around, in bulk (#1452): for each live code here, which of ``runs`` it is aimed at.

        Keyed by the code's pk, in ``runs``' order. A site wide code (:meth:`everywhere`) or one
        that is not :meth:`live` has no entry, as it is nobody's to hand out on a QR; an empty
        list is a code aimed at none of ``runs``. The scope is :meth:`scoped_to`'s: the class's
        own codes and its instructors'. Two queries, whatever the number of codes or runs.
        """
        runs = list(runs)
        codes = list(self.live().exclude(pk__in=self.model.objects.everywhere().values("pk")))
        taught: dict[int, set[int]] = {}
        for member_id, offering_id in ClassInstructor.objects.filter(
            class_offering__in=[run.pk for run in runs]
        ).values_list("member_id", "class_offering_id"):
            taught.setdefault(member_id, set()).add(offering_id)
        return {
            code.pk: [
                run
                for run in runs
                if run.pk == code.class_offering_id or run.pk in taught.get(code.instructor_id or 0, set())
            ]
            for code in codes
        }

    def listed_for_instructor(self, member: "Member") -> "DiscountCodeQuerySet":
        """The codes an instructor's Discount Codes tab lists as working on their classes (#1065).

        The site wide codes, the own codes of each class they teach that is still running, and
        their own instructor codes, even before they teach anything. Two kinds that
        :meth:`honoured_on` accepts are left off on purpose: a co-teacher's instructor code
        (it works only on the class they share, and that class's Overview lists it), and a code
        aimed at a class that has finished, been cancelled or been archived (nobody can use it
        any more).
        """
        classes = ClassOffering.objects.for_instructor(member)
        over = classes.completed().values("pk")
        running = classes.exclude(status__in=[ClassOffering.Status.CANCELLED, ClassOffering.Status.ARCHIVED]).exclude(
            pk__in=over
        )
        scopes = (
            Q(class_offering__isnull=True, instructor__isnull=True)
            | Q(class_offering__in=running.values("pk"))
            | Q(instructor=member)
        )
        return self.filter(scopes)

    def made_by(self, user_pk: int) -> "DiscountCodeQuerySet":
        """The codes the account ``user_pk`` made: the admin list's Made by filter (#1184)."""
        return self.filter(created_by_id=user_pk)

    def makers(self) -> "models.QuerySet[User]":
        """Every account that made at least one code, by name: the Made by filter's choices (#1184)."""
        from django.contrib.auth.models import User

        return (
            User.objects.filter(pk__in=self.exclude(created_by=None).values("created_by"))
            .select_related("member")
            .order_by("first_name", "last_name", "username")
        )

    def personal_for(self, member: "Member") -> "DiscountCode | None":
        """``member``'s personal code (#1065), or ``None`` when they have none."""
        return self.filter(instructor=member, is_personal=True).first()

    def ensure_personal_for(self, member: "Member") -> "DiscountCode":
        """``member``'s personal code, made now if they have none (#1065). Idempotent.

        A member who already has a live code aimed at their classes (an admin made one, #764)
        keeps it: the oldest live one becomes their personal code and nothing new is made. A
        switched off or unapproved one is left as it is, and a new code is made beside it, since
        a personal code that checkout refuses is no use to hand out.

        A new code is the first of :func:`personal_code_candidates` nobody holds: the first name
        plus the percent in ``SiteConfiguration.instructor_code_discount_pct`` (JACQUELINE10),
        then letters of the last name (JACQUELINEF10), then A, B, C (JACQUELINEFINGERA10). It is
        approved and active from the start, with no use limit, no dates and no auto apply, and
        is never sent anywhere: the instructor shares it themselves.

        Two writers can race. Every attempt starts by reading the member's personal code again,
        so when another writer gave them one first, that code is returned; when another took the
        picked code (or marked the adopted one first), the taken codes are read again and the
        next free one is tried, up to :data:`PERSONAL_CODE_ATTEMPTS` attempts in all.

        Called by ``Member.save`` when teaching access is granted, so every grant path makes one,
        and by the instructor's pages for anyone who can teach and still has none.

        Raises:
            IntegrityError: When every attempt lost a race for its code.
        """
        from core.models import SiteConfiguration

        pct = SiteConfiguration.load().instructor_code_discount_pct
        stem = personal_code_stem(member.greeting_name)
        attempts = 0
        while True:
            # Read afresh on every pass: a writer that won the last race has committed by now.
            existing = self.personal_for(member)
            if existing is not None:
                return existing
            adopted = oldest_live_instructor_code(self, member)
            code = ""
            if adopted is None:
                taken = set(self.filter(code__startswith=stem).values_list("code", flat=True))
                code = next(
                    candidate
                    for candidate in personal_code_candidates(member.greeting_name, member.full_legal_name, pct)
                    if candidate not in taken
                )
            try:
                # Only the write sits in the savepoint, so a lost race undoes this attempt alone.
                with transaction.atomic():
                    if adopted is not None:
                        adopted.is_personal = True
                        adopted.save(update_fields=["is_personal"])
                        return adopted
                    return self.create(
                        code=code,
                        description=PERSONAL_CODE_DESCRIPTION,
                        discount_pct=pct,
                        instructor=member,
                        is_personal=True,
                        is_approved=True,
                        is_active=True,
                    )
            except IntegrityError:
                attempts += 1
                if attempts >= PERSONAL_CODE_ATTEMPTS:
                    raise

    def site_wide_live(self) -> "DiscountCodeQuerySet":
        """The codes anyone can type at checkout on any class: no scope, active and approved, by code.

        The date window and the use cap stay with :meth:`DiscountCode.is_currently_valid` at
        redemption; a code outside its window is still worth listing, dates and all, which is
        what the composer's Discounts step does (#428).
        """
        return self.everywhere().filter(is_active=True, is_approved=True).order_by("code")

    def usable_by(self, member: "Member | None") -> "DiscountCodeQuerySet":
        """The codes the buyer ``member`` may use: all of them for an Active member, else none that are Members only (#1072).

        The queryset form of :meth:`DiscountCode.usable_by`, sharing its :meth:`DiscountCode.buyer_is_member` test.
        """
        if DiscountCode.buyer_is_member(member):
            return self
        return self.filter(members_only=False)

    def best_auto_apply_for(
        self, offering: "ClassOffering", base_price_cents: int, *, member: "Member | None"
    ) -> "DiscountCode | None":
        """The auto-apply code for this class and buyer that drops ``base_price_cents`` furthest.

        Walks this offering's currently-valid, approved, active auto-apply codes
        and returns the one yielding the lowest final price, or ``None`` when no
        such code qualifies. A code qualifies when it is aimed at this class (its own
        or its instructor's), or when it is site wide and Members only, which is how
        MEMBER10 reaches every class (#1901). Any other site wide code never auto applies, and a
        Members only code is skipped unless the buyer ``member`` could type it (#1072).
        """
        best: DiscountCode | None = None
        best_price: int | None = None
        for code in (
            (self.scoped_to(offering) | self.everywhere().filter(members_only=True))
            .usable_by(member)
            .filter(
                is_active=True,
                is_approved=True,
                auto_apply=True,
            )
        ):
            if not code.is_currently_valid():
                continue
            final = code.apply_to(base_price_cents)
            if best_price is None or final < best_price:
                best = code
                best_price = final
        return best


class DiscountApprover(NamedTuple):
    """A user's discount-approval capability, resolved once so a whole list of codes
    can be checked without a per-row Member query.

    ``approves_any`` is True for an admin, a superuser or a Discount Code Administrator,
    who may approve every code; nobody else approves any (#1185 removed self approval).
    ``user_pk`` is the acting user's pk.
    """

    user_pk: int | str | None
    approves_any: bool

    def can_approve(self, code: "DiscountCode") -> bool:
        """Whether this approver may approve ``code``: no DB query."""
        return self.approves_any


class DiscountCode(models.Model):
    class Scope(models.TextChoices):
        """Where a code works (#764). Derived from the scope fields, never stored."""

        EVERYWHERE = "everywhere", "Everywhere"
        ONE_CLASS = "class", "One class"
        INSTRUCTOR = "instructor", "An instructor's classes"

    code = models.CharField(max_length=40, unique=True, help_text="Uppercase code — normalized on save.")
    description = models.CharField(max_length=255, blank=True, help_text="Admin-only description.")
    discount_pct = models.PositiveIntegerField(null=True, blank=True, help_text="Percent off (0-100).")
    discount_fixed_cents = models.PositiveIntegerField(null=True, blank=True, help_text="Flat cents off.")
    valid_from = models.DateField(null=True, blank=True, help_text="First date the code is valid.")
    valid_until = models.DateField(null=True, blank=True, help_text="Last date the code is valid.")
    max_uses = models.PositiveIntegerField(null=True, blank=True, help_text="Cap total uses. Null = unlimited.")
    use_count = models.PositiveIntegerField(default=0, help_text="Incremented on each successful registration.")
    is_active = models.BooleanField(default=True, help_text="Admin toggle to disable without deleting.")
    is_approved = models.BooleanField(
        default=False,
        help_text=(
            "Codes are usable only once approved. A code an admin makes starts unapproved until an admin "
            "approves it; a code an instructor makes is approved as it is made."
        ),
    )
    class_offering = models.ForeignKey(
        "ClassOffering",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="discount_codes",
        help_text=(
            "When set, this code only applies to that one class. "
            "When null, the code is global and any class can use it."
        ),
    )
    instructor = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="instructor_discount_codes",
        help_text=(
            "When set, this code works on every class this member teaches, now and later (#764). "
            "Never set together with class_offering; both null means the code works everywhere."
        ),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="User who created this code (audit + lets instructors manage their own codes).",
    )
    auto_apply = models.BooleanField(
        default=False,
        help_text=(
            "When on, the code is automatically applied for any eligible registrant. "
            "Useful for class-scoped promotional pricing without making customers type a code."
        ),
    )
    is_personal = models.BooleanField(
        default=False,
        # The release before this one inserts codes without the column while this migrates (STANDARDS §10).
        db_default=False,
        help_text=(
            "This instructor's personal code (#1065): made when they were given teaching access, shown "
            "to them on My Classes and Discount Codes. At most one per instructor. Moving the code off its "
            "instructor (reassign) ends it being their personal code. A new personal code is made on the "
            "instructor's next visit, so to stop one, switch it off rather than delete or reassign it."
        ),
    )
    members_only = models.BooleanField(
        default=False,
        # The release before this one inserts codes without the column while this migrates (STANDARDS §10).
        db_default=False,
        help_text=(
            "Members only (#1072): checkout takes this code only from a signed in member whose status is "
            "Active. Anyone else is told to sign in and pays full price, and it never auto applies to them."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = DiscountCodeQuerySet.as_manager()

    class Meta:
        ordering = ["code"]
        constraints = [
            models.CheckConstraint(
                condition=(Q(discount_pct__isnull=False) | Q(discount_fixed_cents__isnull=False)),
                name="discount_has_value",
            ),
            # A code has one scope: a class, an instructor, or neither (everywhere), never both (#764).
            models.CheckConstraint(
                condition=(Q(class_offering__isnull=True) | Q(instructor__isnull=True)),
                name="discount_scope_exclusive",
            ),
            # A personal code is aimed at its instructor, and each instructor has at most one (#1065).
            models.CheckConstraint(
                condition=(Q(is_personal=False) | Q(instructor__isnull=False)),
                name="discount_personal_instructor",
            ),
            models.UniqueConstraint(
                fields=["instructor"],
                condition=Q(is_personal=True),
                name="discount_one_personal",
            ),
        ]

    @property
    def request_bell_path(self) -> str:
        """The admin discount code list, anchored on this code: the staff digest line's link."""
        from django.urls import reverse

        return f"{reverse('classes:admin_discount_codes')}#code-{self.pk}"

    def __str__(self) -> str:
        return self.code

    def save(self, *args, **kwargs) -> None:
        creating = self._state.adding
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)
        if creating:
            from classes import activity

            activity.log(
                CmsActivity.Kind.DISCOUNT_CODE_CREATED,
                class_offering=self.class_offering,
                actor=self.created_by,
                payload={"code": self.code, "auto_apply": self.auto_apply},
            )

    def apply_to(self, price_cents: int) -> int:
        if self.discount_pct is not None:
            return int(price_cents * (100 - self.discount_pct) / 100)
        if self.discount_fixed_cents is not None:
            return max(0, price_cents - self.discount_fixed_cents)
        return price_cents

    @staticmethod
    def buyer_is_member(member: "Member | None") -> bool:
        """True when ``member`` may use a Members only code (#1072): they exist and their status is Active.

        The buyer is the signed in user's member, so ``None`` (signed out, or an account with no
        member) is never one. Former, Guest, Invited and Suspended are not either. This is the
        one place checkout asks who is buying: a member's price is always a Members only code, typed or
        applied by itself, and never a price of its own (#557).
        """
        from membership.models import Member

        return member is not None and member.status == Member.Status.ACTIVE

    def usable_by(self, member: "Member | None") -> bool:
        """True when the buyer ``member`` may use this code: any code but a Members only one, which needs :meth:`buyer_is_member`."""
        return not self.members_only or self.buyer_is_member(member)

    def is_currently_valid(self) -> bool:
        if not self.is_active:
            return False
        if not self.is_approved:
            return False
        today = date_type.today()
        if self.valid_from and today < self.valid_from:
            return False
        if self.valid_until and today > self.valid_until:
            return False
        if self.max_uses is not None and self.use_count >= self.max_uses:
            return False
        return True

    @classmethod
    def approver_for(cls, user: "AbstractBaseUser | AnonymousUser | None") -> DiscountApprover:
        """Resolve ``user``'s approval capability once (a single Member query).

        Callers rendering a list of codes should resolve this once and reuse the
        returned :class:`DiscountApprover` for every row (via ``approver.can_approve(code)``)
        instead of calling :meth:`can_be_approved_by` per row, which repeats the Member
        lookup for the same user N times.

        Admins, superusers and Discount Code Administrators may approve any code; nobody
        else approves one. Anonymous or unlinked users can never approve.
        """
        if user is None or not getattr(user, "is_authenticated", False):
            return DiscountApprover(user_pk=None, approves_any=False)
        from membership.models import AdminCapability, Member

        # Fold the DISCOUNT_APPROVER check into the Member lookup as an EXISTS subquery so
        # the whole resolution stays a single query (the docstring's contract) instead of a
        # second round-trip via ``has_admin_capability``.
        member = (
            Member.objects.filter(user_id=cast("int | str", user.pk), status=Member.Status.ACTIVE)
            .annotate(
                _holds_discount_cap=Exists(
                    AdminCapability.objects.filter(
                        member=OuterRef("pk"), capability=AdminCapability.Capability.DISCOUNT_APPROVER
                    )
                )
            )
            .first()
        )
        approves_any = bool(
            getattr(user, "is_superuser", False)
            or (member is not None and (member.is_fog_admin or getattr(member, "_holds_discount_cap")))
        )
        return DiscountApprover(user_pk=user.pk, approves_any=approves_any)

    def can_be_approved_by(self, user: "AbstractBaseUser | AnonymousUser | None") -> bool:
        """Whether ``user`` may approve (activate) this discount code.

        Convenience for a single-code check (e.g. the approve action guard). When
        checking many codes for one user, resolve :meth:`approver_for` once and call
        ``approver.can_approve(code)`` per row to avoid an N+1 on the Member lookup.

        Args:
            user: The acting user (may be anonymous or ``None``).

        Returns:
            ``True`` when the user is authorized to flip ``is_approved`` on this code.
        """
        return self.approver_for(user).can_approve(self)

    def approve(self, user: "AbstractBaseUser | AnonymousUser | None" = None) -> None:
        """Mark this discount code approved so it becomes usable.

        Approval is a deliberate forward action by an admin or a Discount Code
        Administrator. Idempotent: approving an already-approved code is a no-op
        beyond the write.

        Args:
            user: The acting user. Accepted so every call site passes the
                approver, but not recorded — the model has no approver column
                today. Authorization is the caller's responsibility (see
                :meth:`can_be_approved_by`).
        """
        self.is_approved = True
        self.save(update_fields=["is_approved"])

    def unapprove(self) -> None:
        """Revoke approval, returning the code to pending so it can't be used.

        The admin-side counterpart to :meth:`approve` — lets an admin turn an
        approved code back off without deleting it. Idempotent.
        """
        self.is_approved = False
        self.save(update_fields=["is_approved"])

    @property
    def scope(self) -> "DiscountCode.Scope":
        """Where this code works today: one class, one instructor's classes, or everywhere."""
        if self.class_offering_id:
            return self.Scope.ONE_CLASS
        if self.instructor_id:
            return self.Scope.INSTRUCTOR
        return self.Scope.EVERYWHERE

    @property
    def scope_label(self) -> str:
        """The Scope column: \"Everywhere\", the class title or the instructor's name.

        Callers list with ``select_related(\"class_offering\", \"instructor\")``.
        """
        offering = self.class_offering
        if offering is not None:
            return offering.title
        instructor = self.instructor
        if instructor is not None:
            return instructor.display_name
        return str(self.Scope.EVERYWHERE.label)

    def scope_sentence(self, *, future: bool = False) -> str:
        """One line on where this code works, in the words the Re-assign modal uses (#764).

        ``future`` is the modal's sentence before the save (\"CODE will work only on Title.\");
        the default is the message after it (\"CODE now works only on Title.\"). The modal's
        live rewrite builds the future form in the browser from the same words.
        """
        verb = "will work" if future else "now works"
        offering = self.class_offering
        if offering is not None:
            return f"{self.code} {verb} only on {offering.title}."
        instructor = self.instructor
        if instructor is not None:
            return f"{self.code} {verb} on every class {instructor.staff_label} teaches, now and later."
        return f"{self.code} {verb} on every class."

    @property
    def amount_label(self) -> str:
        """What the code takes off, in words: \"20% off\" or \"$15.00 off\" (#1184)."""
        if self.discount_pct is not None:
            return f"{self.discount_pct}% off"
        return f"${(self.discount_fixed_cents or 0) / 100:,.2f} off"

    def tell_staff_instructor_made(self, maker: "Member") -> None:
        """Queue the 8 AM staff digest line for a code an instructor just made (#1184).

        The code is live already: nobody approves it. The line says who made it, what it
        takes off and where it works ("Ana made SPRING20, 20% off, Intro to Forging"), and
        links to the code on the admin list, where an admin can switch Active off.
        """
        self._tell_staff(f"{maker.staff_label} made {self.code}, {self.amount_label}, {self._where}", "made")

    def tell_staff_instructor_changed(self, maker: "Member", *, uses_changed: bool) -> None:
        """Queue a digest line for an instructor's edit to the discount, scope or uses limit (#1184).

        The line reads "Ana changed SPRING5: now 100% off, all their classes", with the uses
        limit added when that is what changed. Every such edit is its own line.
        """
        line = f"{maker.staff_label} changed {self.code}: now {self.amount_label}, {self._where}"
        if uses_changed:
            line += f", {self.max_uses} uses" if self.max_uses is not None else ", unlimited uses"
        self._tell_staff(line, f"changed:{timezone.now().isoformat()}")

    @property
    def _where(self) -> str:
        offering = self.class_offering
        return offering.title if offering is not None else "all their classes"

    def _tell_staff(self, title: str, what: str) -> None:
        from core.events.emit import emit
        from core.events.registry import DISCOUNT_CODE_INSTRUCTOR_MADE

        emit(
            DISCOUNT_CODE_INSTRUCTOR_MADE,
            actor=self.created_by,
            target=self,
            context={},
            title=title,
            body="It works now. To stop it, open the code and switch Active off.",
            # Absolute: the email channel uses this verbatim, and a bare path is dead in mail.
            url=f"{settings.MEMBER_BASE_URL}{self.request_bell_path}",
            period=f"discount:{self.pk}:{what}",
        )

    def reassign(self, *, class_offering: "ClassOffering | None" = None, instructor: "Member | None" = None) -> None:
        """Point this code at one class, at every class one instructor teaches, or back at every class (#764).

        Only the scope moves: approval, dates, uses and auto apply stay as they are, so a code
        an admin already approved keeps working the moment it lands on its new target.

        Args:
            class_offering: The one class the code should work on.
            instructor: The member whose classes, now and later, the code should work on.
            Neither means everywhere.

        Raises:
            ValueError: When both targets are given; a code has one scope.
        """
        if class_offering is not None and instructor is not None:
            raise ValueError("A discount code works on one class or on an instructor's classes, not both.")
        if self.is_personal and (instructor is None or instructor.pk != self.instructor_id):
            # A personal code moved off its instructor is no longer theirs (#1065); the new
            # instructor may already have one, and only one is allowed.
            self.is_personal = False
        self.class_offering = class_offering
        self.instructor = instructor
        self.save(update_fields=["class_offering", "instructor", "is_personal"])


class Waiver(models.Model):
    class Kind(models.TextChoices):
        LIABILITY = "liability", "Liability"
        MODEL_RELEASE = "model_release", "Photo Release"

    registration = models.ForeignKey(
        "Registration",
        on_delete=models.CASCADE,
        related_name="waivers",
        help_text="The registration this waiver belongs to.",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices, help_text="Which waiver was signed.")
    waiver_text = models.TextField(help_text="Full text as shown at time of signing (audit record).")
    signature_text = models.CharField(max_length=255, help_text="Name typed as signature.")
    signed_for = models.CharField(
        max_length=201,
        blank=True,
        help_text=(
            "Who the signer signed for, when a buyer signs for the person taking a gifted class (#1490 part 6). "
            "Blank when the person taking the class signed."
        ),
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True, help_text="Client IP at time of signing.")
    signed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-signed_at"]
        constraints = [
            models.UniqueConstraint(fields=["registration", "kind"], name="uq_waiver_registration_kind"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} for registration {self.registration_id}"


class RegistrationGift(models.Model):
    """The buyer behind a seat someone else paid for: a gift (#1490 part 6) or a seat booked in a group order (#1671).

    The registration's own name and email are the attendee's, who takes the seat and gets the class
    emails. This row is the buyer, who paid, gets the receipt and any refund. ``kind`` says which: a
    gift's buyer signed the waiver for the recipient and the recipient gets the gift email; a group
    seat's attendee signs their own waiver and gets a confirmation naming who booked them, with no
    gift wording anywhere. A registration with no row here was bought by the person taking the class.
    """

    class Kind(models.TextChoices):
        GIFT = "gift", "Gift"
        GROUP_SEAT = "group_seat", "Group seat"

    registration = models.OneToOneField(
        "Registration",
        on_delete=models.CASCADE,
        related_name="gift",
        help_text="The gifted seat.",
    )
    buyer_first_name = models.CharField(max_length=100, help_text="The buyer's first name.")
    buyer_last_name = models.CharField(max_length=100, help_text="The buyer's last name.")
    buyer_email = models.EmailField(help_text="Where the buyer's receipt, refund receipt and any payment link go.")
    buyer_phone = models.CharField(max_length=20, blank=True, help_text="The buyer's phone, if they gave one.")
    buyer_member = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="class_gifts_bought",
        help_text="The signed in member who bought it, whose credit it spent and gets back; blank for a guest.",
    )
    message = models.TextField(max_length=500, blank=True, help_text="The buyer's note to the recipient.")
    kind = models.CharField(
        max_length=20,
        choices=Kind.choices,
        default=Kind.GIFT,
        db_default=Kind.GIFT,
        help_text="A gift, or a seat booked for someone in a group order (#1671), who signs their own waiver.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the gift was made.")

    def __str__(self) -> str:
        if self.kind == self.Kind.GROUP_SEAT:
            return f"Seat booked by {self.buyer_name} for registration {self.registration_id}"
        return f"Gift from {self.buyer_name} for registration {self.registration_id}"

    @property
    def buyer_name(self) -> str:
        """The buyer's full name."""
        return f"{self.buyer_first_name} {self.buyer_last_name}".strip()


class RegistrationStatus(models.TextChoices):
    """Registration lifecycle. Lives at module level so ``Registration.Meta`` can read it.

    A nested class body cannot see the names of the class body enclosing it, so a
    ``Status`` defined inside ``Registration`` is invisible to ``Registration.Meta``
    — and the seat-uniqueness constraint has to name its statuses there. Exposed as
    ``Registration.Status`` below, which is how the rest of the app spells it.
    """

    PENDING = "pending", "Pending payment"
    CONFIRMED = "confirmed", "Confirmed"
    WAITLISTED = "waitlisted", "Waitlisted"
    CANCELLED = "cancelled", "Cancelled"
    REFUNDED = "refunded", "Refunded"


class RegistrationSource(models.TextChoices):
    """Where a booking was made. Exposed as ``Registration.Source``."""

    SITE = "site", "This site"
    EVENTBRITE = "eventbrite", "Eventbrite"
    GIFTED = "gifted", "Gifted"


SEAT_HOLDING_REGISTRATION_STATUSES = (
    RegistrationStatus.CONFIRMED,
    RegistrationStatus.PENDING,
    RegistrationStatus.WAITLISTED,
)
"""Statuses that still occupy a place in a class: paid, part-way through paying, or queued.

The one definition behind ``RegistrationQuerySet.seat_holding``, ``ClassOffering``'s
seat math, and the ``uq_registration_seat_email`` constraint. CANCELLED and
REFUNDED are absent on purpose: someone who cancels is free to sign up again.
"""


CAPACITY_CONSUMING_REGISTRATION_STATUSES = (
    RegistrationStatus.CONFIRMED,
    RegistrationStatus.PENDING,
)
"""Statuses that take a seat out of the room: paid, or part-way through paying.

Narrower than ``SEAT_HOLDING_REGISTRATION_STATUSES`` by exactly one status. A
WAITLISTED row holds a place in the queue and no seat, which is why it does not count
against ``capacity`` and why a waitlisted person can still be told a class is sold out.
"""


SELF_CANCEL_REFUND_NOTICE = timedelta(hours=48)
"""How far ahead of the first session a registrant's own cancel is refunded in full (#1450).

The locked class FAQ promises it: "Canceling with 48+ hours' notice: No fee."
"""


class RegistrationRestoreCharge(models.TextChoices):
    """What a staff Restore does about money (#1450). Exposed as ``Registration.RestoreCharge``.

    ``KEPT`` is never chosen: it is what a Restore is when the payment stands. Staff choose
    between the other two when money was refunded or never paid.
    """

    KEPT = "kept", "Payment kept"
    PAYMENT_LINK = "payment_link", "Send payment link"
    NO_CHARGE = "no_charge", "Confirm with no charge"


ABANDONED_HOLD_SWEEP_AGE = timedelta(hours=2)
"""How old a PENDING signup must be before the sweep will look at its checkout at all.

Strictly longer than ``billing.stripe_utils.CLASS_CHECKOUT_SESSION_LIFETIME`` (1 h), which
is the whole point: inside that hour the registrant may still be paying, and a resumed
signup mints a fresh session on the same row without touching ``registered_at``, so age
alone is never permission to cancel. Past the threshold the sweep still asks Stripe and
still leaves a live session alone — the age only decides who gets asked about.
"""

# Stamped on a signup whose checkout ran out before it was paid. Read by staff in the
# activity feed, so it says what happened rather than naming a webhook.
EXPIRED_HOLD_CANCEL_REASON = "The checkout for this signup expired before it was paid."
# Same event, reached through Stripe's delayed-notification failure rather than a timeout.
FAILED_PAYMENT_CANCEL_REASON = "The delayed payment for this signup did not go through."
# Stamped on a signup whose buyer pressed Back on the payment page (#1951).
WENT_BACK_CANCEL_REASON = "The buyer went back from the payment page without paying."
#: The ways a signup that reached the payment page ends unpaid: an abandoned cart (#1951). An order its own
#: browser started again is not one, since the order that replaced it goes on.
ABANDONED_CART_REASONS = (EXPIRED_HOLD_CANCEL_REASON, FAILED_PAYMENT_CANCEL_REASON, WENT_BACK_CANCEL_REASON)
# Stamped on a signup its registrant cancelled from their own page. A payment landing on it
# afterwards never brings it back: they said they are not coming, and its held credit is gone.
SELF_CANCEL_REASON = "self-serve"


#: :attr:`Registration.took_payment` as a filter: a Stripe payment, or credit spent on a signup past PENDING.
TOOK_PAYMENT = ~Q(stripe_payment_id="") | (Q(credit_cents__gt=0) & ~Q(status=RegistrationStatus.PENDING))

#: The ``payload["source"]`` the old class site's signup import stamped on each signup's
#: ``registration_created`` activity row (#1003, ``RegistrationQuerySet.with_pre_cms``).
LEGACY_SIGNUP_SOURCE = "classes.pastlives.space"

#: Demo money (#983): a registration on a ``demo-`` slugged class with no Stripe payment behind
#: it, or one fully refunded. A ``demo-`` slug alone proves nothing, because a real class titled
#: "Demo Day" is slugged ``demo-day-<date>``; real money on it always counts.
_DEMO_MONEY = Q(class_offering__slug__startswith=DEMO_SLUG_PREFIX) & (
    Q(stripe_payment_id="") | Q(_succeeded_refund_cents__gte=F("amount_paid_cents"))
)


class RegistrationQuerySet(models.QuerySet["Registration"]):
    def _with_succeeded_refund_cents(self) -> "RegistrationQuerySet":
        """Alias each row's succeeded refund total, summed in a subquery so no join multiplies it."""
        from billing.models import PaymentRefund

        total = (
            PaymentRefund.objects.filter(registration=OuterRef("pk"), status=PaymentRefund.Status.SUCCEEDED)
            .values("registration")
            .annotate(cents=Sum("amount_cents"))
            .values("cents")
        )
        return self.alias(_succeeded_refund_cents=Coalesce(Subquery(total), 0))

    def demo_money(self) -> "RegistrationQuerySet":
        """Registrations that are demo money: on a ``demo-`` class, unpaid through Stripe or fully refunded (#983)."""
        return self._with_succeeded_refund_cents().filter(_DEMO_MONEY)

    def without_demo_money(self) -> "RegistrationQuerySet":
        """Every registration finance counts: all but demo money, so real money on a ``demo-`` slug stays (#983)."""
        return self._with_succeeded_refund_cents().exclude(_DEMO_MONEY)

    def with_pre_cms(self) -> "RegistrationQuerySet":
        """Annotate ``is_pre_cms``: True for a signup the old class site's import wrote (#1003).

        The check is the import marker alone; payment is not checked, since the import wrote every
        such signup as paid.

        The line is drawn per signup, not per class: the 2026-09-30 import stamped each imported
        signup with a ``registration_created`` activity row whose payload names the old site and
        carries the old ``legacy_signup_uuid``. A signup paid through plfog's own checkout has no
        such row, even on a class imported from the old site. A ``pi_`` id proves nothing here:
        the old site's Stripe account wrote them too.
        """
        marker = CmsActivity.objects.filter(
            registration=OuterRef("pk"),
            kind=CmsActivity.Kind.REGISTRATION_CREATED,
            payload__source=LEGACY_SIGNUP_SOURCE,
            payload__has_key="legacy_signup_uuid",
        )
        return self.annotate(is_pre_cms=Exists(marker))

    def pre_cms(self) -> "RegistrationQuerySet":
        """Signups the old class site's import wrote (``with_pre_cms``): never in a plfog total or payout."""
        return self.with_pre_cms().filter(Q(is_pre_cms=True))

    def without_pre_cms(self) -> "RegistrationQuerySet":
        """Every signup but the old class site's (``with_pre_cms``): the ones plfog's own checkout took."""
        return self.with_pre_cms().filter(Q(is_pre_cms=False))

    def with_class_dates_in(self, start: date_type | None, end: date_type | None) -> "RegistrationQuerySet":
        """Registrations whose class runs on a day from ``start`` through ``end``, inclusive (#911).

        Days are the site's (Pacific) calendar days. A scheduled class is in range when one of
        its sessions starts on such a day. A flexible class has no sessions to count, so it is
        in range when its booking window overlaps the range, a blank end of the window being
        open on that side. A flexible class with no window at all has no class date anywhere,
        so it counts by the registration's own day: when payment confirmed, else when it was
        made. Either bound may be ``None`` (open on that side); with neither, every row is
        returned.
        """
        if start is None and end is None:
            return self
        zone = timezone.get_default_timezone()
        flexible = Q(class_offering__scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        no_window = Q(class_offering__flexible_starts_on__isnull=True, class_offering__flexible_ends_on__isnull=True)
        sessions = ClassSession.objects.filter(class_offering=OuterRef("class_offering"))
        window = flexible & ~no_window
        booked = Q()
        if start is not None:
            first_moment = datetime.combine(start, datetime.min.time(), tzinfo=zone)
            sessions = sessions.filter(starts_at__gte=first_moment)
            window &= Q(class_offering__flexible_ends_on__isnull=True) | Q(class_offering__flexible_ends_on__gte=start)
            booked &= Q(registration_day__gte=first_moment)
        if end is not None:
            day_after = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=zone)
            sessions = sessions.filter(starts_at__lt=day_after)
            window &= Q(class_offering__flexible_starts_on__isnull=True) | Q(
                class_offering__flexible_starts_on__lte=end
            )
            booked &= Q(registration_day__lt=day_after)
        scheduled = Exists(sessions) & ~flexible
        return self.alias(registration_day=Coalesce("confirmed_at", "registered_at")).filter(
            window | scheduled | (flexible & no_window & booked)
        )

    def net_paid_cents_total(self) -> int:
        """Sum of :attr:`Registration.net_paid_cents` across these rows, in one query (#1450).

        Money refunded is not money collected, whatever the row's status: a refunded registration
        staff restored with no charge is CONFIRMED again and keeps its gross ``amount_paid_cents``.
        """
        rows = self._with_succeeded_refund_cents().annotate(
            _net_paid_cents=Greatest(F("amount_paid_cents") - F("_succeeded_refund_cents"), Value(0))
        )
        return int(rows.aggregate(total=Coalesce(Sum("_net_paid_cents"), 0))["total"])

    def places_total(self) -> int:
        """The class places these signups take: one each, or their option's people (#1842)."""
        return int(self.aggregate(total=Sum("places", default=0))["total"])

    def places_per_class(self, outer: str = "pk") -> Coalesce:
        """:meth:`places_total` as a subquery annotation: this queryset's rows of each class, never inflated by a join.

        ``outer`` is the annotated row's path to the class: ``pk`` on a class queryset.
        """
        rows = self.filter(class_offering=OuterRef(outer)).order_by().values("class_offering")
        total = rows.annotate(total=Sum("places")).values("total")
        return Coalesce(Subquery(total, output_field=IntegerField()), Value(0))

    def seat_holding(self) -> "RegistrationQuerySet":
        """Rows still occupying a place: confirmed, pending payment, or waitlisted."""
        return self.filter(status__in=SEAT_HOLDING_REGISTRATION_STATUSES)

    def abandoned_holds(self, *, now: datetime | None = None) -> "RegistrationQuerySet":
        """PENDING rows older than :data:`ABANDONED_HOLD_SWEEP_AGE` — candidates, not verdicts.

        Age is the cheap filter that decides which rows are worth a Stripe round trip.
        Whether a candidate actually loses its seat is decided by what Stripe says about
        its session, in :meth:`release_abandoned_holds`.
        """
        cutoff = (now or timezone.now()) - ABANDONED_HOLD_SWEEP_AGE
        return self.filter(status=RegistrationStatus.PENDING, registered_at__lt=cutoff)

    def abandoned_carts(self) -> "RegistrationQuerySet":
        """Signups that reached the payment page and ended unpaid (#1951); ``cancelled_at`` is when.

        One row per seat: the seats of a group order share their ``stripe_session_id``. A payment that
        landed after the signup was let go is on its row, so that one was paid and is not here.
        """
        return self.filter(
            status=RegistrationStatus.CANCELLED,
            cancellation_reason__in=ABANDONED_CART_REASONS,
            stripe_payment_id="",
        ).exclude(stripe_session_id="")

    def release_abandoned_holds(self, *, now: datetime | None = None) -> tuple[int, int]:
        """Sweep abandoned class checkouts — Stripe-verified, never on age alone.

        The backstop behind ``checkout.session.expired``: a webhook that never arrived,
        an endpoint that was down, or a row that predates the expiry being set at all
        (production is carrying 14 of those). For each candidate, Stripe's answer decides:

        * **paid** → the webhook was lost. Confirm the row through the same code path the
          webhook uses, so the fan-out, the idempotency and the orphan handling are
          identical. This is the recovery half, and it is why the sweep asks before it acts.
        * **open** → somebody is mid-checkout on a session #419 re-minted on this row.
          Left alone. ``registered_at`` says the row is old; the session says the person
          is not.
        * **complete but unpaid** → a delayed-notification payment (ACH and friends) that
          Stripe has not settled yet. Left alone; ``async_payment_succeeded`` /
          ``async_payment_failed`` own that row's ending.
        * **expired**, no session id ever stored, or an id Stripe does not recognise → the
          seat is released by cancelling the row. Never deleted: it carries the signed
          waiver, the custom answers and its audit trail.
        * **Stripe unreachable** → skipped and logged. The next tick retries; an
          unanswerable question is not permission to take somebody's seat.

        That last rule is about Stripe declining to answer, and it is worth keeping apart
        from Stripe answering "no such session", which is what ``resource_missing`` is.
        Treating the two the same is how this sweep first shipped, and in production every
        one of its candidates was an id from before the keys moved to live: eleven seats it
        re-asked about every tick, forever, and released none of.

        Known and deliberately not closed here: ``registered_at`` is the wrong clock for a row
        whose hold started later than its creation. ``_claim_waitlist_spot`` flips a waitlister
        to PENDING and saves before minting the session, so for the length of that Stripe call
        a month-old row is a candidate with no session id, and the session-less branch above
        would cancel the seat the member was just told had opened. The window is one network
        call against a fifteen-minute tick. It is not closed by rewriting ``registered_at`` on
        claim, because that field is ``auto_now_add`` creation time that the roster displays
        and ``waitlist_position`` compares against; and not by a dedicated hold timestamp,
        because that is a schema change and its own ticket. The webhook half of the same race
        **is** closed, in ``_release_seat_for_session``.

        Returns:
            ``(released, recovered)`` — seats cancelled, and lost-webhook payments confirmed.
        """
        from billing import stripe_utils

        released = 0
        recovered = 0
        for registration in self.abandoned_holds(now=now).select_related("class_offering"):
            # No stored session means none was ever attached (a crash between minting and
            # saving): nothing to verify, and nothing that could still be paid.
            if registration.stripe_session_id:
                session = None
                try:
                    session = stripe_utils.retrieve_checkout_session(session_id=registration.stripe_session_id)
                except stripe_utils.CheckoutSessionNotFound:
                    # Stripe answered: there is no such session. Falls through to the
                    # release below, the same ending as a row that never stored an id at
                    # all, because that is what this row now is — an id nothing can verify
                    # and nothing can ever report as paid. Retrying it forever is what kept
                    # these seats held.
                    logger.warning(
                        "Class hold sweep: Stripe has no session %s for registration %s; releasing the seat.",
                        registration.stripe_session_id,
                        registration.pk,
                    )
                except Exception:
                    logger.exception(
                        "Class hold sweep: could not verify session for registration %s; retrying next tick.",
                        registration.pk,
                    )
                    continue
                if session is not None:
                    if session["payment_status"] == "paid":
                        from classes.webhook_handlers import apply_paid_class_session

                        if apply_paid_class_session(registration.pk, session) == "confirmed":
                            recovered += 1
                        continue
                    if session["status"] in ("open", "complete"):
                        continue
            if registration.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON):
                released += 1
        return released, recovered


class Registration(models.Model):
    # Transient (non-persisted) attribute a view sets before a status-changing
    # save() to attribute a confirm/refund action in the audit feed. Unset on a
    # fresh instance — read via getattr(..., None).
    _acting_user: "User | None"
    # Transient flag ``promote_from_waitlist`` sets around its save() so the
    # CONFIRMED-transition dispatch logs WAITLIST_PROMOTED instead of the
    # payment-flavored REGISTRATION_CONFIRMED. Unset elsewhere — read via getattr.
    _promoting: bool
    # Transient flag ``restore`` sets around its save() so the status dispatch logs nothing:
    # ``restore`` logs the one REGISTRATION_RESTORED row itself (#1450). Unset elsewhere.
    _restoring: bool
    # Annotated by ``RegistrationQuerySet.with_pre_cms`` (#1003) only; a row loaded without it has none.
    is_pre_cms: bool

    Status = RegistrationStatus
    Source = RegistrationSource
    RestoreCharge = RegistrationRestoreCharge

    class_offering = models.ForeignKey(
        ClassOffering,
        on_delete=models.PROTECT,
        related_name="registrations",
        help_text="The class this registration is for.",
    )
    member = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="class_registrations",
        help_text="Auto-linked when email matches a verified Member email.",
    )
    first_name = models.CharField(max_length=100, help_text="Registrant first name.")
    last_name = models.CharField(max_length=100, help_text="Registrant last name.")
    pronouns = models.CharField(max_length=50, blank=True, help_text="Optional pronouns.")
    email = models.EmailField(help_text="Registrant email — drives member linking + self-serve link.")
    phone = models.CharField(max_length=20, blank=True, help_text="Optional phone.")
    address_line1 = models.CharField(max_length=255, blank=True, help_text="Street address (optional).")
    address_city = models.CharField(max_length=100, blank=True, help_text="City (optional).")
    address_state = models.CharField(max_length=50, blank=True, help_text="State or region (optional).")
    address_zip = models.CharField(max_length=20, blank=True, help_text="Postal / ZIP code (optional).")
    prior_experience = models.TextField(blank=True, help_text="Free-text prior-experience question.")
    looking_for = models.TextField(
        blank=True, help_text="Free-text 'what are you hoping to get out of this?' question."
    )
    discount_code = models.ForeignKey(
        DiscountCode,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        help_text="Discount code used at registration, if any.",
    )
    # The price option as it was picked (#1842 part 2), copied so an edit to the option never changes what
    # this person agreed to. All blank, and one place, on a class with one price.
    price_option = models.ForeignKey(
        "ClassPriceOption",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,  # the copy below is what was bought; a signup may outlive its first class (move_to)
        related_name="registrations",
        help_text="The option picked. Blank for the class's own price, or once the option's class was deleted.",
    )
    option_name = models.CharField(
        max_length=80,
        blank=True,
        default="",
        db_default="",
        help_text="The option's name when picked. Blank when the class had one price.",
    )
    option_price_cents = models.PositiveIntegerField(
        null=True, blank=True, help_text="The option's full price when picked, before any sale or code."
    )
    option_included = models.TextField(
        blank=True, default="", db_default="", help_text="What the option included when picked."
    )
    places = models.PositiveSmallIntegerField(
        default=1,
        db_default=1,
        help_text="The class places this signup takes: the people its option covers, else 1.",
    )
    amount_paid_cents = models.PositiveIntegerField(default=0, help_text="Amount actually paid (after discount).")
    credit_cents = models.PositiveIntegerField(
        default=0,
        help_text=(
            "The part of amount_paid_cents paid with dollar credit (#1490 part 4); the card paid the rest. "
            "Held while the signup is PENDING and given back if its checkout is abandoned."
        ),
    )
    released_credit_cents = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text=(
            "The credit this signup was holding when it was cancelled unpaid, all given back (#1951). The card "
            "would have paid the rest of amount_paid_cents. 0 on a signup cancelled before this was kept."
        ),
    )
    hand_paid_cents = models.PositiveIntegerField(
        default=0,
        help_text=(
            "The part of amount_paid_cents staff marked paid by hand (cash, check), never through Stripe. "
            "No refund here sends it back; the refunders return it by hand (#1490 part 4b)."
        ),
    )
    balance_payment_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "The Stripe PaymentIntent of a Payment Link that paid the balance after a first card charge "
            "(stripe_payment_id), so a refund can reach both charges (#1583). Blank when there was one charge."
        ),
    )
    balance_paid_cents = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text="What the balance_payment_id charge took, in cents; part of amount_paid_cents (#1583).",
    )
    payment_due_cents = models.PositiveIntegerField(
        default=0,
        help_text=(
            "What this registration owes, stamped at promote time. 0 = nothing owed "
            "(normal flow, free class, or fully settled at registration)."
        ),
    )
    payment_link_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Last time a payment-link email was sent for this registration. Display-only "
            "('Link sent Aug 26'); dedupe lives in the emit period."
        ),
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        help_text="Lifecycle status.",
    )
    stripe_session_id = models.CharField(max_length=255, blank=True, help_text="Stripe Checkout Session ID.")
    stripe_payment_id = models.CharField(max_length=255, blank=True, help_text="Stripe PaymentIntent ID on confirm.")
    self_serve_token = models.CharField(
        max_length=128,
        unique=True,
        db_index=True,
        help_text="Random token used in /classes/my/<token>/ self-serve URL.",
    )
    waitlist_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Stamped when this waitlisted registrant has been emailed that a "
            "spot opened up. Used to avoid double-notifying and to expire the "
            "claim window."
        ),
    )
    order_number = models.CharField(
        max_length=12,
        blank=True,
        unique=True,
        help_text="Human-readable confirmation number shown in emails and used by the guest lookup flow (PL-XXXX-YY).",
    )
    wants_newsletter = models.BooleanField(
        default=False,
        help_text=(
            "Is this registration a newsletter opt-in? True when the registrant ticked the box, and also "
            "when the box was hidden because they had already opted in elsewhere."
        ),
    )
    create_account = models.BooleanField(
        default=False,
        help_text=(
            "Did an anonymous registrant opt into having a passwordless Past Lives account created once their "
            "booking is confirmed? Always False for already-logged-in registrants."
        ),
    )
    subscribed_to_mailchimp = models.BooleanField(default=False, help_text="Whether MailChimp subscribe succeeded.")
    cancellation_reason = models.TextField(blank=True, help_text="Internal reason recorded when an admin cancels.")
    registered_at = models.DateTimeField(auto_now_add=True, help_text="When this registration was created.")
    confirmed_at = models.DateTimeField(null=True, blank=True, help_text="When payment confirmed, if any.")
    cancelled_at = models.DateTimeField(null=True, blank=True, help_text="When this registration was cancelled.")
    # A flexible class is booked one student at a time, so it finishes one student at a time.
    # Before this, Cancel class was the only way an instructor could say "done", and it told
    # every student the class was cancelled and every admin that refunds were owed.
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the instructor marked this student finished with a flexible class. Status stays Confirmed.",
    )
    # Eventbrite bookings (#652). db_default on each: the migration applies while the previous
    # release still serves, and its INSERTs omit these columns (STANDARDS.md section 10).
    source = models.CharField(
        max_length=10,
        choices=RegistrationSource.choices,
        default=RegistrationSource.SITE,
        db_default=RegistrationSource.SITE,
        help_text="Where the booking was made: this site, a ticket bought on Eventbrite, or a free seat gifted (#1703).",
    )
    gifted_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="class_seats_gifted",
        help_text="The instructor or admin who gave this free seat with Gift a Class (#1703); blank otherwise.",
    )
    eventbrite_order_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text="The Eventbrite order this ticket was bought in. One order can hold several registrations.",
    )
    eventbrite_attendee_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text="The Eventbrite attendee (one ticket) this registration is. Unique, so a redelivered order adds nothing.",
    )
    # Where the person came from before signing up (core.visit_source), so "where do our registrations come
    # from" is answered here rather than only in Google Analytics (Morlock, 2026-12-08).
    came_from_source = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text="The utm_source on the link they arrived by, e.g. instagram, craigslist, newsletter. Blank if untagged.",
    )
    came_from_medium = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text="The utm_medium on the link they arrived by, e.g. social, email, classified.",
    )
    came_from_campaign = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text="The utm_campaign on the link they arrived by, e.g. dec-catalog.",
    )
    came_from_site = models.CharField(
        max_length=253,
        blank=True,
        default="",
        db_default="",
        help_text="The website that sent them, by name only (google.com), when the link carried no utm_source.",
    )
    came_via = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "The pastlives.space link they clicked to get here (website · homepage), when the website carried "
            "over where they were before it; the came_from fields then hold that earlier source."
        ),
    )
    # The visitor's FIRST touch, from the 90-day pl_src cookie (core.visit_source), beside the latest one the
    # came_from fields hold (2026-12-29). The same as came_from when this browser came only one way.
    first_source = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text="The utm_source of the first link this browser arrived by in the last 90 days. Blank if untagged.",
    )
    first_medium = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text="The utm_medium of that first link.",
    )
    first_campaign = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text="The utm_campaign of that first link.",
    )
    first_site = models.CharField(
        max_length=253,
        blank=True,
        default="",
        db_default="",
        help_text="The website that first sent this browser, by name only, when that first link carried no utm_source.",
    )
    click_id_kind = models.CharField(
        max_length=20,
        blank=True,
        default="",
        db_default="",
        help_text="Which ad click ID the latest link carried: meta (fbclid) or google (gclid). The ID itself is not kept.",
    )

    objects = RegistrationQuerySet.as_manager()

    class Meta:
        ordering = ["-registered_at"]
        indexes = [
            models.Index(fields=["email"]),
            models.Index(fields=["class_offering", "status"]),
            models.Index(
                fields=["eventbrite_order_id"],
                condition=~models.Q(eventbrite_order_id=""),
                name="registration_eb_order_idx",
            ),
        ]
        constraints = [
            # One seat per person per class. The double-click that used to create a
            # second row (and eat a second seat) now cannot reach the table at all.
            # Conditional so a cancelled or refunded registrant can sign up again.
            models.UniqueConstraint(
                fields=["class_offering", "email"],
                condition=models.Q(status__in=SEAT_HOLDING_REGISTRATION_STATUSES),
                name="uq_registration_seat_email",
            ),
            models.UniqueConstraint(
                fields=["eventbrite_attendee_id"],
                condition=~models.Q(eventbrite_attendee_id=""),
                name="uq_registration_eb_attendee",
            ),
        ]

    @property
    def consumes_seat(self) -> bool:
        """Whether this row is one of the ones taking a seat out of the room right now.

        The register view asks so it can tell a registrant apart from a stranger when a
        class reads as full: if the row filling the last seat is this person's own, the
        class is not sold out to them and their signup is not a waitlist signup.
        """
        return self.status in CAPACITY_CONSUMING_REGISTRATION_STATUSES

    def __str__(self) -> str:
        return f"{self.email} → {self.class_offering.title}"

    # --- Who pays: the buyer of a gift, else the person taking the class (#1490 part 6) -----

    @property
    def gift_or_none(self) -> RegistrationGift | None:
        """This seat's gift row, or None when the person taking the class bought it."""
        try:
            return self.gift
        except RegistrationGift.DoesNotExist:
            return None

    @property
    def is_gift(self) -> bool:
        """Whether someone else gave this seat to the person taking the class: a gift, never a booked group seat."""
        gift = self.gift_or_none
        return gift is not None and gift.kind == RegistrationGift.Kind.GIFT

    @property
    def paid_by_someone_else(self) -> bool:
        """Whether someone other than the person taking the class pays for this seat: a gift or a booked group seat.

        Their money mail and any refund go to that buyer, and the buyer is never sent this person's page.
        """
        return self.gift_or_none is not None

    @property
    def booked_by(self) -> RegistrationGift | None:
        """The buyer who booked this seat for the person taking it in a group order (#1671), else None."""
        gift = self.gift_or_none
        return gift if gift is not None and gift.kind == RegistrationGift.Kind.GROUP_SEAT else None

    @property
    def full_name(self) -> str:
        """The name of the person taking the class."""
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def display_name(self) -> str:
        """The name to show staff: the person's name, or their email while a gifted seat has none yet (#1703)."""
        return self.full_name or self.email

    @property
    def greeting_name(self) -> str:
        """The name an email greets: the first name, or "there" while a gifted seat has none yet (#1703)."""
        return self.first_name or "there"

    @property
    def is_gifted(self) -> bool:
        """Whether this is a free seat an instructor or admin gave with Gift a Class (#1703)."""
        return self.source == RegistrationSource.GIFTED

    @property
    def payer_email(self) -> str:
        """Where money mail goes: Stripe's receipt, a payment link and the refund receipt."""
        gift = self.gift_or_none
        return gift.buyer_email if gift is not None else self.email

    @property
    def payer_name(self) -> str:
        """The full name of whoever pays for this seat, or their email when it has no name."""
        gift = self.gift_or_none
        return (gift.buyer_name if gift is not None else self.full_name) or self.payer_email

    @property
    def payer_first_name(self) -> str:
        """The first name money mail greets."""
        gift = self.gift_or_none
        return gift.buyer_first_name if gift is not None else self.first_name

    @property
    def payer_member(self) -> Member | None:
        """The member whose credit this seat spends and gets back: a gift's signed in buyer, else the attendee's member."""
        gift = self.gift_or_none
        return gift.buyer_member if gift is not None else self.member

    @property
    def payer_member_id(self) -> int | None:
        """The pk of :attr:`payer_member`, read without loading the member."""
        gift = self.gift_or_none
        return gift.buyer_member_id if gift is not None else self.member_id

    def describe_activity(self, activity: SiteActivity) -> ActivityLine:
        """The Activity Feed's line for a row about this seat (#1330): what happened, and in which class.

        The registrant is named beside it (:attr:`SiteActivity.who`), never by their email.
        """
        return ActivityLine(headline=f"{activity.get_kind_display()}: {self.class_offering.title}")

    @property
    def activity_log_name(self) -> str:
        """The registrant as the activity log names them (#1330), never by email.

        A member by their preferred name only (:attr:`Member.activity_log_name`); a guest by the
        name they typed, else ``Registration #<id>``.
        """
        if self.member is not None:
            return self.member.activity_log_name
        return f"{self.first_name} {self.last_name}".strip() or f"Registration #{self.pk}"

    @property
    def activity_url(self) -> str:
        """The class's registrations in the teaching portal, for the activity log's link (#1330)."""
        from django.urls import reverse

        return reverse("classes:teach_class_registrations", args=[self.class_offering_id])

    @property
    def is_eventbrite(self) -> bool:
        """Whether this seat was bought on Eventbrite, so its money and refunds live there."""
        return self.source == self.Source.EVENTBRITE

    def save(self, *args, **kwargs) -> None:
        creating = self._state.adding
        prior_status = None
        prior_class_id = None
        if not creating:
            prior_status, prior_class_id = (
                type(self)._default_manager.values_list("status", "class_offering_id").get(pk=self.pk)
            )
        if creating and not self.self_serve_token:
            self.self_serve_token = secrets.token_urlsafe(48)
        if creating and not self.order_number:
            self.order_number = self._generate_order_number()
        if creating and not self.option_name:
            # A seat made without a pick (a gift, a staff or Eventbrite seat) is the class's own price (#1842).
            choices = self.class_offering.price_choices
            if choices:
                self.take_choice(choices[0])
        super().save(*args, **kwargs)
        if creating and self.member_id is None:
            self.link_member_by_email()
        self._dispatch_status_notification(creating, prior_status)
        self._queue_eventbrite_quantity_push(prior_status, prior_class_id)
        self._queue_mailchimp_tag_sync(prior_status)

    # --- The price option picked (#1842 part 2) -------------------------------------

    #: What :meth:`take_choice` writes.
    CHOICE_FIELDS: ClassVar[tuple[str, ...]] = (
        "price_option",
        "option_name",
        "option_price_cents",
        "option_included",
        "places",
    )

    def take_choice(self, choice: PriceChoice | None) -> None:
        """Copy ``choice`` onto this signup as bought, None for a class with one price; the caller saves."""
        if choice is None:
            self.price_option = None
            self.option_name = self.option_included = ""
            self.option_price_cents = None
            self.places = 1
            return
        self.price_option_id = choice.pk
        self.option_name = choice.name
        self.option_price_cents = choice.price_cents
        self.option_included = choice.included
        self.places = choice.people

    def holds_choice(self, choice: PriceChoice | None) -> bool:
        """Whether this signup was made with exactly ``choice``: same option, name, price, people and texts."""
        return (PriceChoice.agreed(self) if self.option_name else None) == choice

    def places_in(self, target: "ClassOffering") -> int:
        """The places this signup takes once moved into ``target``: the people its option covers, or with no option
        1, unless ``target`` counts people."""
        if self.option_name:
            return self.places
        return self.class_offering.people_per_signup if target.has_price_options else 1

    def option_metadata(self) -> dict[str, str]:
        """The option on this signup as its Checkout carries it, for :meth:`classes.pricing.PriceChoice.paid`; {} with none.

        Stripe keeps 500 characters a value and drops an empty one, so a longer list of what is included is
        cut there and a blank one is left out.
        """
        if not self.option_name:
            return {}
        included = {"option_included": self.option_included[:500]} if self.option_included else {}
        return {
            **included,
            "option_id": str(self.price_option_id or STANDARD_KEY),
            "option_name": self.option_name,
            "option_price_cents": str(self.option_price_cents),
            "option_people": str(self.places),
        }

    def offer_freed_places(self, before: "Registration") -> None:
        """Once this commits, tell the waitlist when this row now takes fewer places than it did ``before`` (#1842)."""
        if before.consumes_seat and self.places < before.places:
            # Robust: a failed email to the waitlist must not stop the buyer's own confirmation after it.
            transaction.on_commit(self.class_offering.promote_next_from_waitlist, robust=True)

    def is_unchanged(self) -> bool:
        """Whether the saved row still has the status and Checkout this copy was read with."""
        row = type(self)._default_manager.values_list("status", "stripe_session_id").get(pk=self.pk)
        return row == (self.status, self.stripe_session_id)

    def is_at_checkout(self, *session_ids: str) -> bool:
        """Whether the row is still this unpaid signup: its option, and no Checkout but ``session_ids`` (#1842).

        Inside a transaction the row is locked, so nothing changes between this answer and the caller's save.
        """
        with transaction.atomic():
            row = type(self)._default_manager.select_for_update().get(pk=self.pk)
        return (
            row.status == self.Status.PENDING
            and row.stripe_session_id in session_ids
            and row.option_metadata() == self.option_metadata()
        )

    def holds_credit(self, cents: int) -> bool:
        """Whether the row and the credit ledger both say this signup holds exactly ``cents``; read under the caller's lock."""
        from billing.models import Credit

        row_cents = type(self)._default_manager.values_list("credit_cents", flat=True).get(pk=self.pk)
        ledger = Credit.objects.held_by(self).aggregate(total=Coalesce(Sum("amount"), 0))["total"]
        return row_cents == cents == -int(ledger)

    @property
    def has_live_offer(self) -> bool:
        """Whether this person was told a spot opened and still has time to claim it (:meth:`ClassOffering.outstanding_waitlist_claims`)."""
        return self.status == self.Status.WAITLISTED and (
            self.waitlist_notified_at is not None and self.waitlist_notified_at >= ClassSettings.claim_window_start()
        )

    def count_people_if_options_came(self) -> None:
        """Take a place for each person this new signup covers when the class got its first options meanwhile (#1842).

        Call in the transaction that inserted the row: the insert waits for a save of the options and holds off
        the next one, so either this or :meth:`ClassOffering.save_price_options` counts the row.
        """
        if ClassPriceOption.objects.filter(class_offering=self.class_offering_id, removed_at__isnull=True).exists():
            self.places = self.class_offering.people_per_signup
            self.save(update_fields=["places"])

    def delete_unpaid(self) -> None:
        """Delete this signup if it is still unpaid under its lock; one paid or confirmed meanwhile stays."""
        with transaction.atomic():
            row = type(self)._default_manager.select_for_update().filter(pk=self.pk, status=self.Status.PENDING).first()
            if row is not None:
                row.delete()

    def start_claim(self) -> bool:
        """Take a waitlist place to payment on a class with one price; False when it left the waitlist meanwhile."""
        with transaction.atomic():
            row = type(self)._default_manager.select_for_update().get(pk=self.pk)
            if row.status != self.Status.WAITLISTED:
                return False
            self.status = self.Status.PENDING
            self.save(update_fields=["status"])
        return True

    @property
    def option_summary(self) -> str:
        """The option bought in one line for a roster or an email: "Walnut frame (2 people)"; else ""."""
        if not self.option_name:
            return ""
        return f"{self.option_name} ({self.places} {'person' if self.places == 1 else 'people'})"

    @property
    def spot_note(self) -> str:
        """What this person's emails say their spot is: the option bought, else the class's people per sign-up."""
        return self.option_summary or self.class_offering.spot_people_note

    def _queue_mailchimp_tag_sync(self, prior_status: str | None) -> None:
        """A booking that starts or stops counting changes the registrant's Mailchimp series tags (#1396).

        Only a confirmed registration is a class booking. A move keeps it confirmed and changes no
        tag; the daily job reads the class date when it runs.
        """
        if (self.status == self.Status.CONFIRMED) == (prior_status == self.Status.CONFIRMED):
            return
        from core.mailchimp_tags import queue_tag_sync

        queue_tag_sync(self.email)

    def _queue_eventbrite_quantity_push(self, prior_status: str | None, prior_class_id: int | None) -> None:
        """After commit, re-push the Eventbrite ticket quantity of each class whose free seats changed.

        A seat changes hands when the row starts or stops taking one, or a seat-taking row moves
        class. Runs on commit so the push reads the committed ``spots_remaining``; a class that is
        not listed returns from :meth:`ClassOffering.push_eventbrite_quantity` without a call.
        """
        takes_seat = self.status in CAPACITY_CONSUMING_REGISTRATION_STATUSES
        took_seat = prior_status in CAPACITY_CONSUMING_REGISTRATION_STATUSES
        moved = prior_class_id is not None and prior_class_id != self.class_offering_id
        if takes_seat == took_seat and not (moved and takes_seat):
            return
        for class_id in {self.class_offering_id, prior_class_id or self.class_offering_id}:
            transaction.on_commit(partial(ClassOffering.push_eventbrite_quantity_for, class_id))

    def _dispatch_status_notification(self, creating: bool, prior_status: str | None) -> None:
        """Dispatch in-app notifications triggered by registration status transitions."""
        from classes import activity

        if getattr(self, "_restoring", False):
            return
        user = self.member.user if (self.member is not None and self.member.user is not None) else None
        # ``_acting_user`` is a transient (non-persisted) attribute a view sets
        # before a status-changing save() to attribute confirm/refund actions in
        # the audit feed. Unset (e.g. the Stripe webhook) → None → "System".
        acting = getattr(self, "_acting_user", None)
        if creating:
            if self.status == self.Status.WAITLISTED:
                activity.log(
                    CmsActivity.Kind.WAITLIST_JOINED, class_offering=self.class_offering, registration=self, actor=user
                )
                # The "Added to the waitlist" in-app row + the dedicated waitlist email now
                # both fan out from the single ``waitlist_confirmed`` event emitted by
                # ``classes.emails.send_waitlist_joined_confirmation`` (called by the register
                # view right after this save). Dispatching it here too would double the bell row.
            else:
                activity.log(
                    CmsActivity.Kind.REGISTRATION_CREATED,
                    class_offering=self.class_offering,
                    registration=self,
                    actor=user,
                )
        elif prior_status is not None and prior_status != self.status:
            if self.status == self.Status.CONFIRMED:
                if getattr(self, "_promoting", False):
                    # A staff promote is not a "Payment confirmed" event — log the
                    # dedicated WAITLIST_PROMOTED row (with what the seat now owes)
                    # instead, so the feed never double-rows the transition.
                    activity.log(
                        CmsActivity.Kind.WAITLIST_PROMOTED,
                        class_offering=self.class_offering,
                        registration=self,
                        actor=acting,
                        payload={"due_cents": self.payment_due_cents},
                    )
                else:
                    activity.log(
                        CmsActivity.Kind.REGISTRATION_CONFIRMED,
                        class_offering=self.class_offering,
                        registration=self,
                        actor=acting,
                    )
                # The in-app "Registration confirmed" row + the confirmation email now
                # both fan out from a single ``registration_confirmed`` event emitted by
                # ``classes.emails.send_registration_confirmation`` (called right after
                # every CONFIRMED transition — free-class view + paid webhook). Dispatching
                # the in-app row here too would double the bell row, so the event owns it.
            elif self.status == self.Status.REFUNDED:
                activity.log(
                    CmsActivity.Kind.REGISTRATION_REFUNDED,
                    class_offering=self.class_offering,
                    registration=self,
                    actor=acting,
                )
                # The refund RECEIPT no longer emits here: it lives with the
                # PaymentRefund row's succeeded transition (billing.refunds), which
                # knows the ACTUAL refunded amount and gives each refund a unique
                # dedupe period so a second partial's receipt still delivers. This
                # save-transition keeps only the audit log above.

    @staticmethod
    def _generate_order_number() -> str:
        """Generate a unique PL-XXXX-YY order number.

        XXXX uses an unambiguous alphabet (no 0/O/I/1 to avoid typos). YY is
        the last two digits of the current year. Retries up to 40 times if
        the random pick collides with an existing row.
        """
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 32 chars; no 0, O, I, 1
        year_suffix = timezone.now().strftime("%y")
        for _ in range(40):
            candidate = "PL-" + "".join(secrets.choice(alphabet) for _ in range(4)) + f"-{year_suffix}"
            if not Registration.objects.filter(order_number=candidate).exists():
                return candidate
        raise RuntimeError("Failed to generate a unique order number after 40 tries.")

    def link_member_by_email(self) -> None:
        from membership.models import Member

        match = (
            Member.objects.filter(
                user__emailaddress__email__iexact=self.email,
                user__emailaddress__verified=True,
            )
            .distinct()
            .first()
        )
        if match is not None:
            self.member = match
            super().save(update_fields=["member"])

    # --- Announcement composer hand-off -------------------------------------

    @property
    def announcement_recipient_token(self) -> str:
        """This registrant as one announcement-composer recipient value, or ``""`` if unreachable.

        Mirrors how :func:`hub.forms.announcement_recipient_choices` builds a class roster, so a
        token minted here always matches a checkbox the composer will render: a registrant with a
        linked app account is ``user:<pk>`` (bell + push + email), and an email-only registrant
        (guest checkout, no account) is ``custom:<lowercased address>`` (email only). A registrant
        with neither has no way to be reached and yields the empty string.
        """
        member = self.member
        if member is not None and member.user is not None:
            return f"user:{member.user.pk}"
        address = (self.email or "").strip().lower()
        return f"custom:{address}" if address else ""

    @property
    def can_receive_class_announcement(self) -> bool:
        """True when the composer's class roster will actually contain this registrant.

        The composer reaches confirmed registrants, plus waitlisted ones when the sender folds
        the waitlist in — the exact set :meth:`ClassOffering.announcement_recipients` returns —
        and only where there is somewhere to send. Everyone else (cancelled, refunded, still
        unpaid) has no checkbox there at all, so handing their token over would pre-check
        nothing and silently leave the whole roster checked instead.
        """
        reachable_statuses = (self.Status.CONFIRMED, self.Status.WAITLISTED)
        return self.status in reachable_statuses and bool(self.announcement_recipient_token)

    @property
    def roster_name(self) -> str:
        """The registrant as a message can name them: their name, else their address, else the row.

        Used in the "these students were left out" notice, so it must never render as an empty
        gap in a list. Name and address are both required at registration; the last fallback is
        for a row that lost them to a direct edit.
        """
        name = f"{self.first_name} {self.last_name}".strip()
        return name or self.email or f"registration #{self.pk}"

    @staticmethod
    def announcement_recipient_tokens(registrations: "Iterable[Registration]") -> list[str]:
        """Deduped composer recipient tokens for ``registrations``, in the order given.

        Two guest registrations can share one address (the same person signing a friend up), and
        the composer's checklist is keyed by token, so a duplicate would be a duplicate checkbox.
        Unreachable registrants (no account, no address) drop out.
        """
        tokens: list[str] = []
        seen: set[str] = set()
        for registration in registrations:
            token = registration.announcement_recipient_token
            if not token or token in seen:
                continue
            seen.add(token)
            tokens.append(token)
        return tokens

    # --- Roster management (staff promote / mark-paid / remove) -------------

    @property
    def balance_due_cents(self) -> int:
        """Cents still owed — the stamped promote-time price minus what has been paid."""
        return max(0, self.payment_due_cents - self.amount_paid_cents)

    @property
    def is_unpaid(self) -> bool:
        """True for a CONFIRMED seat-holder who still owes money (promoted, not yet settled)."""
        return self.status == self.Status.CONFIRMED and self.balance_due_cents > 0

    def compute_promote_price_cents(self) -> int:
        """What this registrant owes if promoted now — mirrors the register form's price engine.

        Uses STORED state (the offering's sale price and any discount code stored
        at waitlist join): sale price first, then the code — unless an active sale
        blocks codes (``sale_allow_discount_codes`` off), in which case the stored
        code is ignored exactly as the form would have refused it. The code is
        applied as stored, with no re-validation — the person entered it in good
        faith. The linked member never changes the price. Someone who picked a price option when they
        joined owes that option's price as it was then (#1842).
        """
        offering = self.class_offering
        price = offering.sale_price_cents
        if self.option_name:
            price = PriceChoice.agreed(self).sale_price_cents
        sale_blocks_codes = offering.sale_is_active and not offering.sale_allow_discount_codes
        if self.discount_code is not None and not sale_blocks_codes:
            price = self.discount_code.apply_to(price)
        return max(0, price)

    def promote_from_waitlist(self, actor: "User | None") -> None:
        """Staff-pick this waitlisted person straight into the class — instantly CONFIRMED.

        Stamps ``payment_due_cents`` from :meth:`compute_promote_price_cents` so the
        deal is frozen at promote time, and logs WAITLIST_PROMOTED (via the
        ``_promoting`` dispatch branch) instead of the payment-flavored confirm row.
        Sends NO email — the caller chooses which promoted email goes out (pay-link
        vs plain), keeping "the registrant hears exactly once" honest. Never fires
        claim links (confirming consumes a seat; only cancel/refund paths promote).
        Over-capacity is allowed — the UI warns, staff know the room.

        Raises:
            RegistrationStateError: If this registration is not WAITLISTED (a
                double-click, stale row, or concurrent promote — first one wins).
        """
        from classes.exceptions import RegistrationStateError

        with transaction.atomic():
            # Guard on a locked refetch, not the in-memory copy — two concurrent
            # promotes serialize here and the second sees the flipped status.
            current = type(self)._default_manager.select_for_update().get(pk=self.pk)
            if current.status != self.Status.WAITLISTED:
                raise RegistrationStateError("Only waitlisted registrations can be added to the class.")
            self.payment_due_cents = self.compute_promote_price_cents()
            self.status = self.Status.CONFIRMED
            self.confirmed_at = timezone.now()
            self._acting_user = actor
            self._promoting = True
            try:
                self.save(update_fields=["payment_due_cents", "status", "confirmed_at"])
            finally:
                self._promoting = False

    def confirm_pending_payment(self, actor: "User | None") -> None:
        """Staff-confirm a signup stuck at PENDING, with what it owes still owed.

        The exit from a dead end. A signup that started a checkout and never finished it
        cannot be marked paid, cannot be sent a payment link and cannot be promoted,
        because every one of those tools guards on ``is_unpaid``, which needs CONFIRMED.
        The only staff move used to be cancel, which is the wrong answer for somebody
        standing at the front desk with cash.

        Confirms with the balance intact rather than as paid, so the ledger stays honest:
        no card money has moved. ``amount_paid_cents`` keeps only the credit the checkout held, because
        on a PENDING row it is not a payment at all — ``classes/views.py`` stamps it with
        the session's price when the Checkout Session is minted. Read as the quote it is,
        it becomes ``payment_due_cents``; read as money, it would silently mark the seat
        paid for and settle a balance nobody collected. ``stripe_payment_id`` is what a
        real charge looks like, and a PENDING row has none.

        **Expires the row's Checkout Session first.** The hosted page is still payable, and
        this reaper is what makes that the normal case rather than a curiosity: before it, a
        stuck PENDING row sat behind a session that had been dead for days, so by the time a
        staffer saw it there was nothing left to pay. Now a PENDING row survives about an hour
        before the expiry releases it, so nearly every one a staffer can still act on has a
        live tab attached. Leaving it open means the member pays the $50 in that tab, the
        webhook finds a CONFIRMED row and orphans the payment, the balance stays owed, and the
        roster goes on offering Mark as Paid and Send Payment Link until somebody collects the
        same $50 twice. Best-effort, in the same shape as the resume path and the orientation
        hold release: Stripe refusing (the session is already expired or complete, or Stripe is
        down) must not block a confirm a staff member is standing there waiting on.

        Sends no email itself — the caller sends the confirmation, exactly as
        ``promote_from_waitlist`` leaves that choice to its caller.

        Raises:
            RegistrationStateError: If this registration is not PENDING (already
                confirmed by a webhook that landed first, already cancelled by the
                expiry sweep, or a double-clicked button).
        """
        from classes.exceptions import RegistrationStateError

        with transaction.atomic():
            # Guard on a locked refetch, not the in-memory copy: the payment webhook and
            # the expiry release take the same lock, so a staff confirm racing either of
            # them loses cleanly instead of overwriting the result.
            current = type(self)._default_manager.select_for_update().get(pk=self.pk)
            if current.status != self.Status.PENDING:
                raise RegistrationStateError("Only a signup still waiting on payment can be confirmed by hand.")
            # After the guard, so a confirm that is about to be refused never kills a live
            # checkout the winning path still needs.
            current.expire_checkout_session_best_effort()
            self.payment_due_cents = current.payment_due_cents or current.amount_paid_cents
            # Credit held for the checkout stays spent: it is the one part that was paid (#1490 part 4).
            self.amount_paid_cents = current.credit_cents
            self.status = self.Status.CONFIRMED
            self.confirmed_at = timezone.now()
            self._acting_user = actor
            self.save(
                update_fields=["payment_due_cents", "amount_paid_cents", "status", "confirmed_at"],
            )

    def expire_checkout_session_best_effort(self) -> None:
        """Close this row's hosted Checkout page so an open tab cannot still pay for it.

        Best-effort by design, the same shape as the orientation hold release and the resume
        path: Stripe may refuse (the session is already expired, or already complete, and only
        an ``open`` one can be expired) or be unreachable, and neither is a reason to fail the
        state change the caller has already decided on. A row with no session has nothing to
        close. The session's own ``expires_at`` is the backstop either way.
        """
        from billing import stripe_utils

        if not self.stripe_session_id:
            return
        try:
            stripe_utils.expire_checkout_session(session_id=self.stripe_session_id)
        except Exception:
            logger.info("Could not expire the Checkout session for registration %s (best effort).", self.pk)

    def release_hold(self, *, reason: str, promote_waitlist: bool = True) -> bool:
        """Free the seat an unfinished checkout is holding — by cancelling, never deleting.

        The orientation flow deletes its abandoned holds, and that is right there: an
        orientation hold is a row with nothing on it but a timestamp. A registration is
        not. It carries a signed waiver, the answers to the class's custom questions and
        its own audit trail, and #419 settled that throwing those away is not an
        acceptable way to free a seat. Cancelling frees exactly the same seat —
        ``uq_registration_seat_email`` stops counting a CANCELLED row, so the registrant
        whose checkout ran out is free to sign up again — and keeps the record of what
        happened.

        ``promote_waitlist=False`` frees the seat without emailing the next person waiting, for Back from
        the payment page, which emails nobody (#1951).

        Returns:
            ``True`` when this call is what released the seat. ``False`` when the row had
            already left PENDING — a payment webhook that landed first, a staff confirm, a
            second delivery of the same Stripe event, or the sweep and the webhook arriving
            together. Every release path is idempotent on that answer.
        """
        with transaction.atomic():
            locked = (
                type(self)._default_manager.select_for_update().filter(pk=self.pk, status=self.Status.PENDING).first()
            )
            if locked is None:
                return False
            self.status = self.Status.PENDING  # the locked row says so, whatever this copy held
            # Every caller releases a checkout that is already dead (expired, failed, or expired by the
            # restart itself), so there is no open page left to close.
            self.cancel(reason=reason, expire_session=False, promote_waitlist=False)
        if promote_waitlist:
            self.class_offering.promote_next_from_waitlist()
        return True

    def return_to_waitlist(self) -> None:
        """Put a claimed seat whose checkout never opened back in the queue, giving back any credit it held.

        The claim link still works from WAITLISTED, so the next click can try again (#1490 part 4).
        """
        from billing.credit_spend import release_registration_hold

        with transaction.atomic():
            row = type(self)._default_manager.select_for_update().get(pk=self.pk)
            if row.status != self.Status.PENDING:
                return  # cancelled or paid meanwhile: that stands
            release_registration_hold(self)
            self.status = self.Status.WAITLISTED
            self.save(update_fields=["status", "credit_cents"])

    @property
    def can_mark_complete(self) -> bool:
        """A seat-holder on a flexible class: the one place finishing is per student."""
        return self.status == self.Status.CONFIRMED and self.class_offering.is_flexible

    def mark_complete(self, actor: "User | None") -> None:
        """Mark this student finished with a flexible class.

        Nothing else changes: the booking stays Confirmed and paid, nobody is emailed, and no
        refund is owed. The activity row records who marked it.

        Raises:
            RegistrationStateError: If the class is not flexible, the seat is not held, or the
                student is already marked complete.
        """
        self._set_completed(actor, done=True)

    def undo_complete(self, actor: "User | None") -> None:
        """Clear a Mark complete made by mistake.

        Raises:
            RegistrationStateError: If the student was not marked complete.
        """
        self._set_completed(actor, done=False)

    def _set_completed(self, actor: "User | None", *, done: bool) -> None:
        from classes import activity
        from classes.exceptions import RegistrationStateError

        with transaction.atomic():
            current = (
                type(self)
                ._default_manager.select_related("class_offering")
                .select_for_update(of=("self",))
                .get(pk=self.pk)
            )
            if not current.can_mark_complete:
                raise RegistrationStateError(
                    "Only a student holding a seat in a flexible class can be marked complete."
                )
            if done and current.completed_at is not None:
                raise RegistrationStateError("This student is already marked complete.")
            if not done and current.completed_at is None:
                raise RegistrationStateError("This student isn't marked complete.")
            self.completed_at = timezone.now() if done else None
            self.save(update_fields=["completed_at"])
            activity.log(
                CmsActivity.Kind.REGISTRATION_COMPLETED if done else CmsActivity.Kind.REGISTRATION_COMPLETION_UNDONE,
                class_offering=self.class_offering,
                registration=self,
                actor=actor,
            )

    def mark_paid(self, actor: "User | None", note: str = "") -> None:
        """Settle an unpaid promoted registration by hand (cash, comped, check).

        Sets ``amount_paid_cents`` to the stamped ``payment_due_cents``, logs
        REGISTRATION_MARKED_PAID (actor + optional method note — who/when live on
        the activity row), and bumps the stored discount code's use count exactly
        once, matching the online-payment path. No email — the staff member is
        standing next to the cash box; the activity feed is the record.

        Raises:
            RegistrationStateError: If nothing is owed (unpaid → paid is one-way) —
                including when an in-flight online payment settled the row between
                the caller's fetch and this call (the webhook holds the same lock,
                so the two settlements serialize and the loser hears about it).
        """
        from classes import activity
        from classes.exceptions import RegistrationStateError

        with transaction.atomic():
            # Guard on a locked refetch, not the in-memory copy — the balance
            # webhook runs under the same select_for_update, so a cash mark-paid
            # racing an online payment can never record both silently.
            current = type(self)._default_manager.select_for_update().get(pk=self.pk)
            if not current.is_unpaid:
                raise RegistrationStateError("This registration has no outstanding balance.")
            code_not_yet_counted = current.amount_paid_cents <= current.credit_cents
            self.payment_due_cents = current.payment_due_cents
            self.hand_paid_cents = current.hand_paid_cents + current.payment_due_cents - current.amount_paid_cents
            self.amount_paid_cents = current.payment_due_cents
            self.save(update_fields=["amount_paid_cents", "hand_paid_cents"])
            activity.log(
                CmsActivity.Kind.REGISTRATION_MARKED_PAID,
                class_offering=self.class_offering,
                registration=self,
                actor=actor,
                payload={"note": note},
            )
            if self.discount_code_id and code_not_yet_counted:
                DiscountCode.objects.filter(pk=self.discount_code_id).update(use_count=F("use_count") + 1)
                activity.log(
                    CmsActivity.Kind.DISCOUNT_CODE_REDEEMED,
                    class_offering=self.class_offering,
                    registration=self,
                    payload={"code": self.discount_code.code},  # type: ignore[union-attr]  # discount_code_id guard ensures non-None
                )

    def remove_by_staff(
        self,
        actor: "User | None",
        reason: str = "",
        *,
        refund_cents: int = 0,
        share_decision: str = "",
    ) -> "PaymentRefund | None":
        """Staff-remove this registrant: wraps :meth:`cancel`, then sends the removal notice.

        The removal email lives at THIS layer only, so self-serve cancels and
        refund flows keep their current email behavior untouched. ``cancel`` frees
        the seat, logs the cancel/waitlist-left activity, and fires the auto
        claim-link email to the next un-notified waitlister when a seat opens.

        ``refund_cents`` refunds that much in the same step (#1613), through
        :func:`billing.refunds.issue_refund`, once the removal is saved: a refund Stripe
        rejects leaves the registrant removed, with the FAILED row as the Retry anchor.

        Returns:
            The refund row, or ``None`` when no refund was asked for.

        Raises:
            RegistrationStateError: If this registration is already cancelled/refunded, or was paid or
                changed since it was read; nothing changes.
            RefundError: If the refund fails; the removal stands.
        """
        from classes.exceptions import RegistrationStateError

        if self.status not in (self.Status.CONFIRMED, self.Status.PENDING, self.Status.WAITLISTED):
            raise RegistrationStateError(f"This registration is already {self.get_status_display().lower()}.")
        was_waitlisted = self.status == self.Status.WAITLISTED
        self.cancel(reason=reason, actor=actor)
        from classes.emails import send_removal_notice

        send_removal_notice(self, was_waitlisted=was_waitlisted)
        if not refund_cents:
            return None
        from billing.refunds import issue_refund

        return issue_refund(self, amount_cents=refund_cents, reason=reason, actor=actor, share_decision=share_decision)

    @property
    def refunds_on_remove(self) -> bool:
        """Whether Remove Student offers to refund this signup in the same step (#1613).

        A seat paid in the app with money left to send back. An Eventbrite ticket refunds through
        its own Refund action, and money paid by hand has no Stripe refund to issue.
        """
        return (
            self.status in (self.Status.CONFIRMED, self.Status.PENDING)
            and not self.is_eventbrite
            and self.took_payment
            and self.refundable_here_cents > 0
        )

    def cancel(
        self,
        reason: str = "",
        actor: "User | None" = None,
        *,
        refund_queued: bool = False,
        expire_session: bool = True,
        promote_waitlist: bool = True,
    ) -> None:
        """Cancel this registration and record who did it.

        ``actor`` is the authenticated user who triggered the cancellation —
        an admin from the admin tab, or the registrant from the self-serve
        page. It is threaded into the activity log so the audit feed shows a
        name rather than "System". ``None`` when no human acted (e.g. an
        automated path).

        ``refund_queued`` records on the cancel's activity row that a refund was queued with it
        (:meth:`cancel_by_registrant`, #1450), so :attr:`self_cancel_refund_owed` reads a fact
        rather than inferring one from dates that a reschedule can move.

        A PENDING row's Checkout page is closed too (best effort), so an open tab cannot pay for a
        signup whose held credit just went back. ``expire_session=False`` is for a release whose
        checkout is already dead (:meth:`release_hold`).

        ``promote_waitlist=False`` is for a caller inside its own transaction, which offers the place once
        that commits: telling the next person writes their signup, and holding this one's lock meanwhile
        could wait on a save of the class's options for good.

        Raises:
            RegistrationStateError: If the saved row was paid, cancelled or otherwise moved on since this
                copy was read; nothing changes, so a payment that just landed is never cancelled unseen.
        """
        from classes.exceptions import RegistrationStateError

        previously_held_a_spot = self.status in (self.Status.CONFIRMED, self.Status.PENDING)
        was_confirmed = self.status == self.Status.CONFIRMED
        was_waitlisted = self.status == self.Status.WAITLISTED
        was_pending = self.status == self.Status.PENDING
        with transaction.atomic():
            # The signup before its credit, the order a hold and a payment take them in.
            row = type(self)._default_manager.select_for_update().get(pk=self.pk)
            if (row.status, row.stripe_payment_id) != (self.status, self.stripe_payment_id):
                if row.status == self.Status.CANCELLED:
                    raise RegistrationStateError("This registration is already cancelled.")
                raise RegistrationStateError("This registration was just paid or changed. Check it, then try again.")
            self.status = self.Status.CANCELLED
            self.cancelled_at = timezone.now()
            self.cancellation_reason = reason
            update_fields = ["status", "cancelled_at", "cancellation_reason"]
            if was_pending:
                # An unfinished checkout's credit was only ever a hold, so it goes back (#1490 part 4).
                from billing.credit_spend import release_registration_hold

                self.released_credit_cents = release_registration_hold(self)
                update_fields += ["credit_cents", "released_credit_cents"]
            self.save(update_fields=update_fields)
        if was_pending and expire_session:
            self.expire_checkout_session_best_effort()
        from classes import activity

        activity.log(
            CmsActivity.Kind.WAITLIST_LEFT if was_waitlisted else CmsActivity.Kind.REGISTRATION_CANCELLED,
            class_offering=self.class_offering,
            registration=self,
            actor=actor,
            payload={
                **({"reason": reason} if reason else {}),
                **({"refund_queued": True} if refund_queued else {}),
            },
            # Only a confirmed seat's cancel reaches the site feed and the activity log (#1330): an
            # abandoned checkout, released here by the hold sweep, was never a registration.
            mirror=was_confirmed,
        )
        if previously_held_a_spot and promote_waitlist:
            self.class_offering.promote_next_from_waitlist()

        try:
            from classes.services.mailchimp_subscribe import unsubscribe_registration

            unsubscribe_registration(self)
        except Exception:
            # Mailchimp must never block a cancellation, but a failure here (a bug or an
            # unexpected error) must not vanish — log it with a traceback instead.
            logger.exception("Mailchimp unsubscribe failed for registration %s", self.pk)

    def leave_cancelled_class(self) -> None:
        """A payment landed after its class was cancelled: give the seat back and queue a full refund (#1182).

        Call inside the payment webhook's transaction. The signup is cancelled with the class's
        own cancellation reason, and its refund task is queued in the same transaction
        (:func:`core.tasks.enqueue_in_transaction`), so the two persist together. The payer is
        told by :meth:`ClassOffering.send_cancellation_notice` once the transaction commits.
        Whoever cancelled the class, an instructor, an admin or the minimum, it works the same.
        """
        from classes.tasks import refund_cancelled_class_payment
        from core.tasks import enqueue_in_transaction

        self.cancel(reason=self.class_offering.cancellation_reason)
        enqueue_in_transaction(refund_cancelled_class_payment, self.pk)

    def mark_refunded(self, reason: str = "", actor: "User | None" = None, *, promote_waitlist: bool = True) -> None:
        """Record this registration as refunded — record-only, issues no Stripe refund.

        The actual money refund is issued by hand in the Stripe dashboard; this
        records the decision, frees the spot, and promotes the waitlist. The
        REFUNDED status transition in ``save()`` logs the audit entry and notifies
        the registrant; ``actor`` is threaded through ``_acting_user`` so the feed
        attributes the admin rather than "System".
        """
        previously_held_a_spot = self.status in (self.Status.CONFIRMED, self.Status.PENDING)
        was_pending = self.status == self.Status.PENDING
        self._acting_user = actor
        self.status = self.Status.REFUNDED
        self.cancellation_reason = reason
        with transaction.atomic():
            update_fields = ["status", "cancellation_reason"]
            if was_pending:
                # An unfinished checkout's credit was only ever a hold, so it goes back (#1490 part 4).
                from billing.credit_spend import release_registration_hold

                release_registration_hold(self)
                update_fields.append("credit_cents")
            self.save(update_fields=update_fields)
        if previously_held_a_spot and promote_waitlist:
            self.class_offering.promote_next_from_waitlist()

    # --- Refund engine surface (billing.refunds.RefundableSource) -----------

    @property
    def amount_refunded_cents(self) -> int:
        """Sum of succeeded refunds against this registration's payment, plus every refund's credit part.

        A credit part is back on the credit the moment its refund row is written (#1490 part 4b), so
        it counts even while the card part is pending or failed. Iterates ``refunds.all()`` (not an
        aggregate) so a ``prefetch_related`` caller pays no extra query per row.
        """
        from billing.models import PaymentRefund

        return sum(
            r.amount_cents if r.status == PaymentRefund.Status.SUCCEEDED else r.credit_cents for r in self.refunds.all()
        )

    @property
    def took_payment(self) -> bool:
        """Whether this signup was paid for, by card (a Stripe payment) or with credit (#1490 part 4b).

        A PENDING signup's credit is only a hold, never a payment.
        """
        return bool(self.stripe_payment_id) or (self.credit_cents > 0 and self.status != self.Status.PENDING)

    @property
    def card_paid_cents(self) -> int:
        """The part of ``amount_paid_cents`` the card paid; credit paid the rest (#1490 part 4)."""
        return self.amount_paid_cents - self.credit_cents

    @property
    def credit_left_cents(self) -> int:
        """The credit this signup paid that no refund has given back yet, within what is left to refund."""
        returned = sum(r.credit_cents for r in self.refunds.all())
        return max(0, min(self.credit_cents - returned, self.refundable_cents))

    @property
    def card_left_cents(self) -> int:
        """What is left to refund to the card: never more than Stripe charged less what Stripe gave back.

        Stripe charged what was paid less the credit and less anything staff marked paid by hand.
        """
        left = sum(cents for _, cents in self.card_charges_left())
        return max(0, min(self.refundable_cents - self.credit_left_cents, left))

    def card_charges_left(self) -> list[tuple[str, int]]:
        """Each Stripe charge on this signup with what it can still refund, newest first (#1583).

        A signup has at most two: the first card payment (``stripe_payment_id``) and a Payment Link
        that paid the balance after it (``balance_payment_id``). Stripe charged the first what was paid
        less the credit, the money paid by hand and the second charge. A refund row names its charge in
        ``payment_intent_id``; a blank one (every row before #1583) went to the first.
        """
        from billing.models import PaymentRefund

        if not self.stripe_payment_id:
            return []
        first = self.amount_paid_cents - self.credit_cents - self.hand_paid_cents - self.balance_paid_cents
        charges = [(self.stripe_payment_id, first)]
        if self.balance_payment_id:
            charges.insert(0, (self.balance_payment_id, self.balance_paid_cents))
        sent: dict[str, int] = {}
        for refund in self.refunds.all():
            if refund.status == PaymentRefund.Status.SUCCEEDED:
                intent = refund.payment_intent_id or self.stripe_payment_id
                sent[intent] = sent.get(intent, 0) + refund.card_cents
        return [(intent, max(0, cents - sent.get(intent, 0))) for intent, cents in charges]

    def card_refund_parts(self, card_cents: int) -> list[tuple[str, int]]:
        """Which charges a card refund of ``card_cents`` goes to: the newest first, each capped at what it holds (#1583).

        Raises:
            InvalidRefundAmountError: If the charges together hold less than ``card_cents``.
        """
        from billing.exceptions import InvalidRefundAmountError

        parts: list[tuple[str, int]] = []
        rest = card_cents
        for intent, left in self.card_charges_left():
            take = min(rest, left)
            if take:
                parts.append((intent, take))
                rest -= take
        if rest:
            raise InvalidRefundAmountError(f"The card charges hold {card_cents - rest} cents, not {card_cents}.")
        return parts

    @property
    def refundable_here_cents(self) -> int:
        """What a refund here can send back: the credit still to give back and what Stripe can still return.

        Money paid by hand is left out: it was never refunded automatically and stays with the refunders.
        """
        return self.credit_left_cents + self.card_left_cents

    @property
    def offers_all_as_credit(self) -> bool:
        """Whether the refund modal offers All as credit: credit paid part of it, a card part is left, someone holds credit."""
        from billing.credit_spend import refund_home

        return bool(self.credit_cents) and self.card_left_cents > 0 and refund_home(self) is not None

    def refund_split(self, amount_cents: int, *, all_as_credit: bool) -> "RefundSplit":
        """How a refund of ``amount_cents`` splits between the card and credit (:func:`billing.credit_spend.plan_refund`).

        Raises:
            RefundNotPossibleError: If ``all_as_credit`` and nobody holds credit for this signup.
        """
        from billing.credit_spend import plan_refund, refund_home
        from billing.exceptions import RefundNotPossibleError

        if all_as_credit and refund_home(self) is None:
            raise RefundNotPossibleError("Nobody holds credit for this signup, so it can only go back to the card.")
        return plan_refund(
            amount_cents,
            card_left=self.card_left_cents,
            credit_left=self.credit_left_cents,
            all_as_credit=all_as_credit,
        )

    @property
    def net_paid_cents(self) -> int:
        """What this registration paid and kept: ``amount_paid_cents`` less succeeded refunds, never below 0.

        What every screen and export shows as paid (#1450): a refunded registration staff restored
        with no charge is CONFIRMED again, and its gross amount would read as money still held.
        Iterates the refunds through :attr:`amount_refunded_cents`, so a list prefetches them.
        """
        return max(0, self.amount_paid_cents - self.amount_refunded_cents)

    @property
    def refundable_cents(self) -> int:
        """Cents still available to refund — the paid amount minus succeeded refunds.

        An Eventbrite ticket is refunded whole, through Eventbrite, and leaves no Stripe refund
        row behind: it is refundable while it still holds its seat, and not after.
        """
        if self.is_eventbrite:
            return self.amount_paid_cents if self.status == self.Status.CONFIRMED else 0
        return self.amount_paid_cents - self.amount_refunded_cents

    @property
    def refund_state(self) -> str:
        """``"none" | "partial" | "full" | "failed"`` — the panel/badge vocabulary.

        ``"failed"``: the latest refund attempt is FAILED and no succeeded refund
        has since covered that amount (a later succeeded refund would be the
        latest row). Deliberately NOT a new ``Status`` value — a partially
        refunded registration is still CONFIRMED (the person is still attending),
        and a REFUNDED registration whose covering refund later failed is exactly
        what the Retry action exists for.
        """
        from billing.models import PaymentRefund

        refunds = list(self.refunds.all())  # newest first per PaymentRefund.Meta.ordering
        latest = refunds[0] if refunds else None
        if latest is not None and latest.status == PaymentRefund.Status.FAILED and self.refundable_cents > 0:
            return "failed"
        if self.amount_refunded_cents == 0:
            return "none"
        if self.refundable_cents == 0:
            return "full"
        return "partial"

    @property
    def refund_payment_intent_id(self) -> str:
        """The Stripe PaymentIntent id refunds are issued against (blank when unpaid)."""
        return self.stripe_payment_id

    def refund_receipt_context(self) -> dict[str, Any]:
        """The documented context keys the shared refund service reads (see the protocol)."""

        from classes.emails import _absolute_url

        # A gift's buyer paid, so the buyer gets the refund receipt and is named as the payer (#1490 part 6).
        gift = self.gift_or_none
        payer = self.payer_member
        guest_name = gift.buyer_name if gift is not None else self.full_name
        return {
            "item_title": self.class_offering.title,
            "recipient_email": self.payer_email,
            "recipient_name": self.payer_first_name or "there",
            "payer_name": payer.staff_label if payer is not None else (guest_name or self.payer_email),
            "member": payer,
            # A gift's buyer never gets the recipient's manage link, which can cancel their seat: the class page instead.
            "manage_url": self.class_offering.public_url if gift is not None else _absolute_url(self.manage_path),
            "in_app_url": self.class_offering.public_path if gift is not None else self.manage_path,
        }

    @property
    def manage_path(self) -> str:
        """The self-serve page's path, which can cancel this seat: only ever for the person taking the class."""
        from django.urls import reverse

        return reverse("classes:my_registration", kwargs={"token": self.self_serve_token})

    def on_fully_refunded(self, reason: str, actor: "User | None") -> None:
        """Full-refund bookkeeping: status to REFUNDED, seat freed, waitlist promoted."""
        self.mark_refunded(reason=reason, actor=actor)

    def issue_refund(
        self,
        *,
        amount_cents: int | None = None,
        reason: str = "",
        actor: "User | None" = None,
        share_decision: str = "",
    ) -> "PaymentRefund":
        """Send a real Stripe refund for this registration — full when ``amount_cents`` is ``None``.

        Thin delegate: the shared billing-side service owns locking, the Stripe
        call, ledger-row lifecycle, the receipt email, and full-refund
        bookkeeping. See :func:`billing.refunds.issue_refund` for the exceptions
        and ``share_decision``.
        """
        from billing.refunds import issue_refund

        return issue_refund(self, amount_cents=amount_cents, reason=reason, actor=actor, share_decision=share_decision)

    def move_to(self, target: "ClassOffering", actor: "User | None" = None) -> None:
        """Reassign this registration to a different class, keeping payment as-is.

        No price reconciliation: ``amount_paid_cents`` is unchanged. The source
        class's waitlist is promoted if this registration was holding a spot
        there. Raises ``ValueError`` if ``target`` is the current class, or if
        moving a seat-holding row there would give this person two seats in the
        same class — ``uq_registration_seat_email`` would reject that write, and a
        staff action deserves a sentence rather than a 500. A cancelled row moves
        freely: it holds no seat, so it collides with nothing. What they bought stays on the row,
        option and people included; moved into a class that counts people, a signup with no option
        takes a place for each person it covers (#1842).

        The registrant is emailed the move notice from here rather than from the two
        calling views (the teaching portal roster and the admin registrations tab), so
        neither path can move somebody silently. A cancelled or refunded row can still
        be reassigned as bookkeeping, and stays silent: telling that person they are
        "in a different class now" would promise a seat they do not hold.
        """
        if target.pk == self.class_offering_id:
            raise ValueError("Cannot move a registration to its current class.")
        already_there = f"{self.first_name} {self.last_name} already has a signup for {target.title}."
        if self.status in SEAT_HOLDING_REGISTRATION_STATUSES and target.live_registration_for_email(self.email):
            raise ValueError(already_there)
        source = self.class_offering
        held_spot = self.status in (self.Status.CONFIRMED, self.Status.PENDING)
        should_notify = self.status in (self.Status.CONFIRMED, self.Status.PENDING, self.Status.WAITLISTED)
        places = self.places
        self.places = self.places_in(target)
        self.class_offering = target
        try:
            # Savepointed: the check above is a read, so two staff moving at once (or a
            # move racing a public signup into the target) can both pass it. The
            # constraint is what actually decides, and the loser gets the same sentence
            # as the reader who lost, never a 500.
            with transaction.atomic():
                self.save(update_fields=["class_offering", "places"])
        except IntegrityError:
            self.class_offering = source
            self.places = places
            raise ValueError(already_there) from None
        from classes import activity

        activity.log(
            CmsActivity.Kind.REGISTRATION_MOVED,
            class_offering=target,
            registration=self,
            actor=actor,
            payload={"from": source.title, "to": target.title},
        )
        if held_spot:
            source.promote_next_from_waitlist()
        # Last, mirroring remove_by_staff: cancel() frees the seat and promotes the
        # waitlist before the removal notice goes out. A send that raises must not
        # strand the seat this move just opened in the source class.
        if should_notify:
            from classes.emails import send_registration_moved

            send_registration_moved(self, source=source)

    # --- Registrant cancel and staff Restore (#1450) --------------------------

    @property
    def dates_changed_since_signup(self) -> bool:
        """True when the instructor changed the class's dates after this registration was made (#1740)."""
        changed = self.class_offering.dates_changed_at
        return changed is not None and self.registered_at < changed

    @property
    def self_cancel_is_late(self) -> bool:
        """True inside 48 hours of the class's first session, when a registrant's own cancel refunds nothing.

        A class with no dated session is never late. Nor is one whose dates changed after this
        registration was made (#1740), until its first session starts: the 48 hours protect the
        instructor from a late change of mind, not from the dates they moved themselves.
        """
        starts = self.class_offering.earliest_session_at
        if starts is None:
            return False
        until_start = starts - timezone.now()
        if self.dates_changed_since_signup:
            return until_start <= timedelta(0)
        return until_start < SELF_CANCEL_REFUND_NOTICE

    @property
    def self_cancel_refund_cents(self) -> int:
        """What the registrant's own cancel would refund right now: everything left on the payment, or 0.

        0 inside 48 hours, and 0 when nothing was paid: paid means :attr:`took_payment`, never
        ``amount_paid_cents``, which an expired checkout leaves set.
        """
        if not self.took_payment or self.self_cancel_is_late:
            return 0
        return self.refundable_here_cents

    @property
    def self_cancel_refund_owed(self) -> bool:
        """True while a refund queued with this row's latest cancel has not started (#1450).

        Read from the record :meth:`cancel_by_registrant` writes, never inferred: the latest
        REGISTRATION_CANCELLED activity carries ``refund_queued``, the row is still CANCELLED, and no
        refund row (any status) has been made since. Once the task runs, its PENDING, FAILED or
        SUCCEEDED ledger row speaks for the refund. A cancel from before this record existed, or a
        late one, has no flag, so a reschedule can never turn it into "owed".
        """
        if self.status != self.Status.CANCELLED:
            return False
        cancel = (
            self.activity.filter(kind=CmsActivity.Kind.REGISTRATION_CANCELLED).order_by("-created_at", "-pk").first()
        )
        if cancel is None or "refund_queued" not in cancel.payload:
            return False
        return not self.refunds.filter(created_at__gte=cancel.created_at).exists()

    def cancel_by_registrant(self, actor: "User | None") -> int:
        """The registrant cancels their own signup; what they paid comes back unless :attr:`self_cancel_is_late`.

        The refund task is queued inside the cancel's transaction
        (:func:`core.tasks.enqueue_in_transaction`), so the cancel and the owed refund persist
        together or not at all, and the worker runs it once the transaction commits. The task
        keeps the cancelled class refund's skip rules, so a rerun refunds nothing twice.

        Returns:
            The cents queued to refund, 0 when nothing is.

        Raises:
            RegistrationStateError: If this registration is already cancelled or refunded, or was paid or
                changed since it was read.
        """
        from classes.exceptions import RegistrationStateError
        from classes.tasks import refund_self_cancelled_payment
        from core.tasks import enqueue_in_transaction

        if self.status not in SEAT_HOLDING_REGISTRATION_STATUSES:
            raise RegistrationStateError("This registration is already cancelled.")
        refund_cents = self.self_cancel_refund_cents
        with transaction.atomic():
            self.cancel(
                reason=SELF_CANCEL_REASON, actor=actor, refund_queued=bool(refund_cents), promote_waitlist=False
            )
            if refund_cents:
                enqueue_in_transaction(refund_self_cancelled_payment, self.pk)
        self.class_offering.promote_next_from_waitlist()
        return refund_cents

    @property
    def can_offer_restore(self) -> bool:
        """Whether the roster offers Restore on this row: cancelled or refunded, and not an Eventbrite ticket.

        An Eventbrite ticket's seat and money live in Eventbrite, so it is put back there.
        """
        return self.status in (self.Status.CANCELLED, self.Status.REFUNDED) and not self.is_eventbrite

    @property
    def restore_price_cents(self) -> int:
        """What a Restore with a payment link would ask for; 0 when the payment stands and staff need not choose.

        Money refunded is what comes due again. Otherwise a Stripe payment stands, and so does a
        balance staff marked paid by hand (its ``amount_paid_cents`` covers ``payment_due_cents``).
        What is left never paid: its quote is ``payment_due_cents`` on a promoted seat, or the
        checkout price an expired checkout stamped into ``amount_paid_cents``.
        """
        if self.amount_refunded_cents:
            return self.amount_refunded_cents
        if self.took_payment:
            return 0
        if self.payment_due_cents and self.amount_paid_cents >= self.payment_due_cents:
            return 0
        return self.payment_due_cents or self.amount_paid_cents

    @property
    def restore_needs_charge_choice(self) -> bool:
        """True when staff must pick Send payment link or Confirm with no charge to Restore."""
        return self.restore_price_cents > 0

    @property
    def restore_refusal(self) -> str:
        """Why staff cannot Restore this registration now, or ``""`` when they can.

        A refund still owed, PENDING or FAILED refuses: landing on a restored seat, its full-refund
        bookkeeping would flip the person back to REFUNDED and free their seat.
        """
        from billing.models import PaymentRefund

        offering = self.class_offering
        if not self.can_offer_restore:
            return "Only a cancelled or refunded signup made on this site can be restored."
        if offering.status == ClassOffering.Status.CANCELLED:
            return "This class is cancelled."
        if offering.flexible_window_ended if offering.is_flexible else offering.has_started:
            return "This class has already started."
        spots = offering.spots_remaining
        if spots == 0:
            return "This class has no seat left."
        if spots is not None and spots < self.places:
            return f"Their option is for {self.places} people and this class has {spots} spot{pluralize(spots)} left."
        if spots is not None and offering.outstanding_waitlist_claims() + self.places > spots:
            return "Someone on the waitlist was offered this spot. Restore once their time to claim it has passed."
        if offering.live_registration_for_email(self.email):
            return f"{self.first_name} already has a signup for this class."
        if self.self_cancel_refund_owed or any(r.status == PaymentRefund.Status.PENDING for r in self.refunds.all()):
            return "A refund for this signup is still on its way. Restore once it has gone through."
        if self.refund_state == "failed":
            return "A refund for this signup failed. Retry or settle it before restoring."
        return ""

    def restore(self, actor: "User | None", charge: RegistrationRestoreCharge | None = None) -> "Registration":
        """Staff put this cancelled or refunded registration back in its class, confirmed.

        With the payment standing (:attr:`restore_price_cents` is 0) the row is confirmed as it
        is and ``charge`` is ignored. Otherwise staff choose:

        - ``NO_CHARGE``: confirmed free. A signup that never paid has its quote cleared; a
          refunded one keeps its ledger as it is.
        - ``PAYMENT_LINK``: the seat is held with the price due and the payment link email
          goes out. A signup that never paid owes its quote on this row. A refunded one gets a
          fresh confirmed row owing the refunded amount, its answers and waivers copied, and
          this row stays as the record: refunds belong to a row, not to a payment, so a second
          payment here would read as already refunded forever.

        Logs one REGISTRATION_RESTORED row naming ``actor`` and the charge. The registrant is
        emailed the payment link, or else their confirmation again, and re-subscribed as a new
        confirm would be.

        Returns:
            The registration that now holds the seat: this one, or the fresh row.

        Raises:
            RegistrationStateError: If :attr:`restore_refusal` refuses, or staff must choose
                a charge and ``charge`` is not one of the two.
        """
        from classes import activity
        from classes.exceptions import RegistrationStateError

        with transaction.atomic():
            # A locked refetch, so a double click or two staff at once restore one seat.
            current = type(self)._default_manager.select_for_update().get(pk=self.pk)
            refusal = current.restore_refusal
            if refusal:
                raise RegistrationStateError(refusal)
            price = current.restore_price_cents
            if price == 0:
                charge = self.RestoreCharge.KEPT
            elif charge not in (self.RestoreCharge.PAYMENT_LINK, self.RestoreCharge.NO_CHARGE):
                raise RegistrationStateError("Choose Send payment link or Confirm with no charge.")
            payload: dict[str, Any] = {"charge": charge.value}
            if charge == self.RestoreCharge.PAYMENT_LINK and current.amount_refunded_cents:
                seat = current._fresh_seat_owing(price)
                payload["restored_from"] = current.pk
            else:
                current._put_back(charge, price)
                seat = current
            activity.log(
                CmsActivity.Kind.REGISTRATION_RESTORED,
                class_offering=seat.class_offering,
                registration=seat,
                actor=actor,
                payload=payload,
            )
        if charge == self.RestoreCharge.PAYMENT_LINK:
            from classes.emails import send_payment_link_email

            send_payment_link_email(seat, actor)
        else:
            from classes.emails import send_registration_confirmation

            # Its own period: the signup's first confirmation already spent reg:<pk>:confirmation.
            send_registration_confirmation(seat, period=f"reg:{seat.pk}:restored:{timezone.now():%Y%m%d%H%M%S}")
        try:
            from classes.services.mailchimp_subscribe import subscribe_registration

            subscribe_registration(seat)
        except Exception:
            # Mailchimp must never undo a restore, but a failure must not vanish either.
            logger.exception("Mailchimp subscribe failed for restored registration %s", seat.pk)
        self.refresh_from_db()
        return seat

    def _restore_save(self, **save_kwargs: Any) -> None:
        """Save a restored seat with the status dispatch quiet, turning a seat collision into a sentence."""
        from classes.exceptions import RegistrationStateError

        self._restoring = True
        try:
            # Savepointed: two restores, or a restore racing a public signup, can both pass the
            # read in restore_refusal; uq_registration_seat_email decides, never a 500.
            with transaction.atomic():
                self.save(**save_kwargs)
        except IntegrityError:
            raise RegistrationStateError(f"{self.first_name} already has a signup for this class.") from None
        finally:
            self._restoring = False

    def _put_back(self, charge: RegistrationRestoreCharge, price: int) -> None:
        """Confirm this row again for :meth:`restore`, settling a never paid quote by ``charge``."""
        fields = ["status", "confirmed_at", "cancelled_at", "cancellation_reason"]
        if charge != self.RestoreCharge.KEPT and not self.took_payment:
            # On a signup that never paid, amount_paid_cents is the checkout's quote, not money
            # (see confirm_pending_payment); left in place it would read as paid.
            self.payment_due_cents = price if charge == self.RestoreCharge.PAYMENT_LINK else 0
            self.amount_paid_cents = 0
            self.stripe_session_id = ""
            fields += ["payment_due_cents", "amount_paid_cents", "stripe_session_id"]
        self.status = self.Status.CONFIRMED
        self.confirmed_at = timezone.now()
        self.cancelled_at = None
        self.cancellation_reason = ""
        self._restore_save(update_fields=fields)

    def _fresh_seat_owing(self, price: int) -> "Registration":
        """A new confirmed row for this refunded registrant, owing ``price``, with answers and waivers copied."""
        copied = (
            "class_offering",
            "member",
            "first_name",
            "last_name",
            "pronouns",
            "email",
            "phone",
            "address_city",
            "address_state",
            "address_zip",
            "prior_experience",
            "looking_for",
            "wants_newsletter",
            *self.CHOICE_FIELDS,
            # Where they came from stays with the seat, so a restored sale is still counted to it (2026-12-29).
            *VISIT_SOURCE_FIELDS,
        )
        fresh = Registration(
            status=self.Status.CONFIRMED,
            confirmed_at=timezone.now(),
            payment_due_cents=price,
            **{name: getattr(self, name) for name in copied},
        )
        fresh._restore_save()
        gift = self.gift_or_none
        if gift is not None:
            # Still bought by someone else: its buyer pays the link and gets any refund, never the attendee (#1490 part 6, #1671).
            RegistrationGift.objects.create(
                registration=fresh,
                buyer_first_name=gift.buyer_first_name,
                buyer_last_name=gift.buyer_last_name,
                buyer_email=gift.buyer_email,
                buyer_phone=gift.buyer_phone,
                buyer_member=gift.buyer_member,
                message=gift.message,
                kind=gift.kind,
            )
        RegistrationAnswer.objects.bulk_create(
            RegistrationAnswer(registration=fresh, question_id=answer.question_id, answer_text=answer.answer_text)
            for answer in self.custom_answers.all()
        )
        for waiver in self.waivers.all():
            copy = Waiver.objects.create(
                registration=fresh,
                kind=waiver.kind,
                waiver_text=waiver.waiver_text,
                signature_text=waiver.signature_text,
                signed_for=waiver.signed_for,
                ip_address=waiver.ip_address,
            )
            # signed_at is auto_now_add; the copy keeps when the person actually signed.
            Waiver.objects.filter(pk=copy.pk).update(signed_at=waiver.signed_at)
        return fresh

    @property
    def waitlist_position(self) -> int | None:
        """Rank among WAITLISTED rows for the same class, lowest = first in line.

        Returns ``None`` for non-waitlisted registrations.
        """
        if self.status != self.Status.WAITLISTED:
            return None
        ahead = Registration.objects.filter(
            class_offering=self.class_offering,
            status=self.Status.WAITLISTED,
            registered_at__lt=self.registered_at,
        ).count()
        return ahead + 1


class RegistrationQuestion(models.Model):
    """A custom question asked of every registrant on every class registration.

    Global by design — no per-class or per-category attachment. Admins curate
    the list via the Django admin. To retire a question without losing
    historical answers, uncheck ``is_active`` rather than deleting.
    """

    class QuestionType(models.TextChoices):
        SHORT_TEXT = "short_text", "Short text"
        LONG_TEXT = "long_text", "Long text"
        YES_NO = "yes_no", "Yes/No"
        SINGLE_CHOICE = "single_choice", "Single choice"

    prompt = models.CharField(max_length=500, help_text="The question shown to the registrant.")
    question_type = models.CharField(
        max_length=20,
        choices=QuestionType.choices,
        default=QuestionType.SHORT_TEXT,
        help_text="Input style — short text, paragraph, yes/no, or pick-one.",
    )
    choices_json = models.JSONField(
        default=list,
        blank=True,
        help_text="Options for SINGLE_CHOICE as a JSON list of strings; ignored for other types.",
    )
    is_required = models.BooleanField(default=False, help_text="When on, the registrant must answer.")
    is_active = models.BooleanField(
        default=True, help_text="Uncheck to retire a question without deleting historical answers."
    )
    sort_order = models.PositiveIntegerField(default=0, help_text="Ascending sort; lower shows first.")
    mailchimp_tag = models.CharField(
        max_length=80,
        blank=True,
        default="",
        help_text=(
            "Optional Mailchimp tag prefix for this question's answers. Leave blank to auto-derive a tag "
            "from the prompt. Only Yes/No and Single Choice answers are pushed to Mailchimp as tags."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self) -> str:
        return self.prompt[:80]

    @property
    def is_taggable(self) -> bool:
        """Whether this question's answers should be pushed to Mailchimp as tags.

        Only Yes/No and Single Choice answers segment cleanly. Free-text
        (short/long) answers make poor tags, so they're recorded on the
        registration but never sent to Mailchimp.
        """
        return self.question_type in (self.QuestionType.YES_NO, self.QuestionType.SINGLE_CHOICE)

    def tag_for(self, answer_text: str) -> str | None:
        """Build the Mailchimp tag for this question's given answer, or None.

        Returns None for non-taggable question types, blank answers, and a
        Yes/No "no" (we only tag the affirmative so segments key on opt-in).
        The tag prefix is the admin-set ``mailchimp_tag`` when present, else a
        slug of the prompt. Single-choice answers append the answer slug; a
        Yes/No "yes" uses the prefix alone.
        """
        from django.utils.text import slugify

        if not self.is_taggable:
            return None
        value = (answer_text or "").strip()
        if not value:
            return None
        prefix = slugify(self.mailchimp_tag) if self.mailchimp_tag else f"q-{slugify(self.prompt)[:40]}"
        if not prefix:
            return None
        if self.question_type == self.QuestionType.YES_NO:
            if value.strip().lower() not in ("yes", "true", "on", "1"):
                return None
            return prefix
        answer_slug = slugify(value)[:40]
        if not answer_slug:
            return None
        return f"{prefix}-{answer_slug}"


class RegistrationAnswer(models.Model):
    """A registrant's answer to one RegistrationQuestion."""

    registration = models.ForeignKey(
        "Registration",
        on_delete=models.CASCADE,
        related_name="custom_answers",
        help_text="The registration the answer belongs to.",
    )
    question = models.ForeignKey(
        RegistrationQuestion,
        on_delete=models.PROTECT,
        related_name="answers",
        help_text="The question being answered.",
    )
    answer_text = models.TextField(blank=True, help_text="Free-form answer text.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["question__sort_order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["registration", "question"], name="uq_registration_answer_question"),
        ]
        indexes = [
            models.Index(fields=["registration"]),
        ]

    def __str__(self) -> str:
        return f"Answer to #{self.question_id} on registration #{self.registration_id}"


class InstructorMessage(models.Model):
    """An email an instructor sent to a selected set of their class registrants.

    The body and recipient list are snapshotted at send time so the audit trail
    stays accurate even if registrations get cancelled or email addresses change
    afterwards.
    """

    instructor = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sent_messages",
        help_text="The member/instructor who sent this, or NULL if sent by an admin.",
    )
    sent_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sent_class_messages",
        help_text="The user who actually sent the message (admin or instructor).",
    )
    class_offering = models.ForeignKey(
        ClassOffering,
        on_delete=models.CASCADE,
        related_name="instructor_messages",
        help_text="The class the recipients are registered for.",
    )
    subject = models.CharField(max_length=255, help_text="Email subject line.")
    body = models.TextField(help_text="Email body as composed (plain text).")
    recipient_count = models.PositiveIntegerField(help_text="Number of registrants BCC'd at send time.")
    bcc_self = models.BooleanField(default=True, help_text="Whether a copy was sent to the instructor's own email.")
    sent_at = models.DateTimeField(auto_now_add=True, help_text="When the message was sent.")

    class Meta:
        ordering = ["-sent_at"]

    def __str__(self) -> str:
        return f"{self.subject} → {self.recipient_count} recipient(s)"


class InstructorMessageRecipient(models.Model):
    """Audit row: one registration that received an InstructorMessage at send time."""

    message = models.ForeignKey(
        InstructorMessage,
        on_delete=models.CASCADE,
        related_name="recipients",
        help_text="The message this row belongs to.",
    )
    registration = models.ForeignKey(
        "Registration",
        on_delete=models.PROTECT,
        related_name="received_instructor_messages",
        help_text="The registration the message was sent to.",
    )
    email = models.EmailField(help_text="The email address used at send time (snapshot).")

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["message", "registration"], name="uq_instructor_message_recipient"),
        ]

    def __str__(self) -> str:
        return f"{self.email} on message #{self.message_id}"


class PastStudentOptOutManager(models.Manager["PastStudentOptOut"]):
    """Who asked to stop an instructor's emails to their past students (#1042)."""

    def record(self, *, instructor: Member, email: str) -> PastStudentOptOut:
        """Remember that ``email`` wants no more past students emails from ``instructor``.

        Idempotent: a second click on the same link finds the row it made. The account that owns
        the address (a verified alias or the account email) is stored with it, so every address
        of that member is skipped, not only the one the email went to.

        Args:
            instructor: The instructor whose emails stop.
            email: The address the email went to.

        Returns:
            The opt out row, new or already there.
        """
        from core.email_prefs import user_for_email

        address = email.strip().lower()
        # The project's user model is Django's User; user_for_email is typed for any auth model.
        user = cast("User | None", user_for_email(address))
        row, created = self.get_or_create(instructor=instructor, email=address, defaults={"user": user})
        if not created and row.user_id is None and user is not None:
            row.user = user
            row.save(update_fields=["user"])
        return row

    def skipped_by(self, instructor: Member) -> tuple[set[int], set[str]]:
        """``(user pks, lowercased addresses)`` an instructor's past students sends leave out.

        The addresses are every stopped address plus every address of every stopped account: its
        account email, its chosen notification email and each verified alias, so a guest
        registration made at any of them is skipped too. Four queries at most.
        """
        from allauth.account.models import EmailAddress
        from django.contrib.auth import get_user_model
        from django.db.models.functions import Lower

        from membership.models import Member

        user_ids: set[int] = set()
        emails: set[str] = set()
        for user_id, email in self.filter(instructor=instructor).values_list("user_id", "email"):
            emails.add(email)
            if user_id is not None:
                user_ids.add(user_id)
        if not user_ids:
            return user_ids, emails
        emails |= set(
            EmailAddress.objects.filter(user_id__in=user_ids, verified=True)
            .annotate(address=Lower("email"))
            .values_list("address", flat=True)
        )
        emails |= set(
            get_user_model()
            .objects.filter(pk__in=user_ids)
            .annotate(address=Lower("email"))
            .values_list("address", flat=True)
        )
        emails |= set(
            Member.objects.filter(user_id__in=user_ids)
            .annotate(address=Lower("notification_email"))
            .values_list("address", flat=True)
        )
        emails.discard("")
        return user_ids, emails


class PastStudentOptOut(models.Model):
    """One person who asked to stop one instructor's emails to their past students (#1042).

    Written by the no login page every such email links to (``classes:stop_past_student_emails``).
    It covers that instructor only: a send from anyone else still reaches the person.
    """

    instructor = models.ForeignKey(
        "membership.Member",
        on_delete=models.CASCADE,
        related_name="past_student_opt_outs",
        help_text="The instructor whose emails to past students this person stopped.",
    )
    email = models.EmailField(help_text="The address the stopped email went to, lowercased.")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="past_student_opt_outs",
        help_text="The account that owns the address when it was stopped, so every address of theirs is skipped.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the person stopped the emails.")

    objects = PastStudentOptOutManager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["instructor", "email"], name="uq_pastoptout_instr_email"),
        ]

    def __str__(self) -> str:
        return f"{self.email} stopped emails from member #{self.instructor_id}"


class CmsActivity(models.Model):
    """Append-only event log for every meaningful CMS happening.

    One row per event. Written via ``classes.activity.log()`` from each
    workflow point (class lifecycle, registration lifecycle, waitlist,
    discount code redemption, etc.) so the admin Activity tab can show a
    single chronological feed. The Kind enum below is the canonical list of
    events the UI knows about; ``payload`` carries any free-form per-kind
    detail the feed wants to render.
    """

    class Kind(models.TextChoices):
        CLASS_CREATED = "class_created", "Class created"
        CLASS_SUBMITTED = "class_submitted", "Submitted for review"
        CLASS_APPROVED = "class_approved", "Approved"
        CLASS_CHANGES_REQUESTED = "class_changes_requested", "Changes requested"
        CLASS_DENIED = "class_denied", "Declined"
        CLASS_PUBLISHED = "class_published", "Published"
        CLASS_ARCHIVED = "class_archived", "Archived"
        CLASS_CANCELLED = "class_cancelled", "Class cancelled"
        CLASS_WITHDRAWN = "class_withdrawn", "Submission withdrawn"
        CLASS_RESTORED = "class_restored", "Restored to draft"
        CLASS_UNPUBLISHED = "class_unpublished", "Taken back to draft"
        # Request a change is gone (#1186); the value stays so the rows it wrote still read.
        CLASS_CHANGE_REQUESTED = "class_change_requested", "Change requested by instructor"
        CLASS_STATE_CHANGED = "class_state_changed", "Class state changed"
        REGISTRATION_CREATED = "registration_created", "Registered"
        REGISTRATION_CONFIRMED = "registration_confirmed", "Payment confirmed"
        REGISTRATION_CANCELLED = "registration_cancelled", "Cancelled"
        REGISTRATION_REFUNDED = "registration_refunded", "Refunded"
        REGISTRATION_PARTIAL_REFUND = "registration_partial_refund", "Partially refunded"
        REGISTRATION_REFUND_FAILED = "registration_refund_failed", "Refund failed"
        REGISTRATION_MOVED = "registration_moved", "Moved"
        REGISTRATION_MARKED_PAID = "registration_marked_paid", "Marked paid"
        REGISTRATION_RESTORED = "registration_restored", "Restored"
        REGISTRATION_COMPLETED = "registration_completed", "Marked complete"
        REGISTRATION_COMPLETION_UNDONE = "registration_completion_undone", "Complete undone"
        PAYMENT_LINK_SENT = "payment_link_sent", "Payment link sent"
        DUPLICATE_PAYMENT = "duplicate_payment", "Duplicate payment received"
        WAITLIST_JOINED = "waitlist_joined", "Joined waitlist"
        WAITLIST_NOTIFIED = "waitlist_notified", "Notified of open spot"
        WAITLIST_LEFT = "waitlist_left", "Left waitlist"
        WAITLIST_PROMOTED = "waitlist_promoted", "Promoted from waitlist"
        DISCOUNT_CODE_CREATED = "discount_code_created", "Discount code created"
        DISCOUNT_CODE_REDEEMED = "discount_code_redeemed", "Discount code redeemed"

    kind = models.CharField(max_length=40, choices=Kind.choices, help_text="What happened.")
    class_offering = models.ForeignKey(
        "ClassOffering",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="activity",
        help_text="Class this event belongs to, when applicable.",
    )
    registration = models.ForeignKey(
        "Registration",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="activity",
        help_text="Registration this event belongs to, when applicable.",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="User who triggered this. Null for system or anonymous events.",
    )
    payload = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Free-form per-kind detail: discount code, notes excerpt, refund "
            "amount, etc. The feed UI is the only consumer."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["class_offering", "-created_at"]),
            models.Index(fields=["kind", "-created_at"]),
        ]
        verbose_name_plural = "CMS activity"

    def __str__(self) -> str:
        return f"{self.get_kind_display()} @ {self.created_at:%Y-%m-%d %H:%M}"


@dataclass(frozen=True)
class FeatureCard:
    """One "What You Get" card on the Host a Class page.

    Parsed from one line of ``ClassSettings.teach_page_features``. ``icon`` is a key from
    :data:`TEACH_PAGE_FEATURE_ICONS`, decoration only, chosen by the card's position.
    """

    title: str
    description: str
    icon: str


@dataclass(frozen=True)
class FaqItem:
    """One Common Questions accordion item on the Host a Class page.

    Split out of the SANITIZED ``ClassSettings.teach_page_faq`` HTML by
    :meth:`ClassSettings.teach_page_faq_items`: the heading text is the question and the
    HTML up to the next heading is the answer, already safe to render.
    """

    question: str
    answer_html: SafeString


class ClassSettings(models.Model):
    liability_waiver_text = models.TextField(help_text="Full liability waiver text shown to all registrants.")
    model_release_waiver_text = models.TextField(
        help_text="Full model-release waiver text shown when a class requires it."
    )
    reminder_hours_before = models.PositiveIntegerField(
        default=24, help_text="Hours before a class session to send the reminder email."
    )
    waitlist_claim_window_hours = models.PositiveIntegerField(
        default=24,
        help_text=(
            "When a waitlisted person is notified that a spot opened, how many "
            "hours they have to register before we move on to the next person."
        ),
    )
    confirmation_email_footer = models.TextField(blank=True, help_text="Custom footer appended to confirmation emails.")
    example_class = models.ForeignKey(
        "classes.ClassOffering",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=(
            "The class page shown as the worked example on the Host a Class page. Leave blank to hide that link."
        ),
    )
    teach_page_title = models.CharField(
        max_length=120,
        blank=True,
        default=DEFAULT_TEACH_PAGE_TITLE,
        help_text="The big headline at the top of the Host a Class page. Leave blank to show no headline.",
    )
    teach_page_lead = models.TextField(
        blank=True,
        default=DEFAULT_TEACH_PAGE_LEAD,
        help_text="The paragraph under the headline. Plain text. Leave blank to show no paragraph.",
    )
    teach_page_features = models.TextField(
        blank=True,
        default=DEFAULT_TEACH_PAGE_FEATURES,
        help_text=(
            "The What You Get cards, one per line, written as Title: description. Six lines make two even rows. "
            "Icons are decoration and follow the position of the line, so reordering the lines moves the icons "
            "with them. Leave blank to hide the section."
        ),
    )
    teach_page_how_it_works = models.TextField(
        blank=True,
        default=DEFAULT_TEACH_PAGE_HOW_IT_WORKS,
        help_text=(
            "The How It Works steps, a numbered list. Each step shows a gold number. "
            "Use the toolbar for bold, lists and links. Leave blank to hide the section."
        ),
    )
    teach_page_expectations = models.TextField(
        blank=True,
        default=DEFAULT_TEACH_PAGE_EXPECTATIONS,
        help_text=(
            "The What We Ask Of You list, a bullet list. Each item shows as a card with a gold check. "
            "Use the toolbar for bold, lists and links. Leave blank to hide the section."
        ),
    )
    teach_page_faq = models.TextField(
        blank=True,
        default=DEFAULT_TEACH_PAGE_FAQ,
        help_text=(
            "The Common Questions section. Make each question a heading and write the answer under it: "
            "every heading becomes one question that opens and closes. "
            "Use the toolbar for bold, lists and links. Leave blank to hide the section."
        ),
    )
    teach_page_cta_title = models.CharField(
        max_length=120,
        blank=True,
        default=DEFAULT_TEACH_PAGE_CTA_TITLE,
        help_text=(
            "The headline on the card at the bottom of the page, above the Start the Tutorial button. "
            "Leave blank to show no headline."
        ),
    )
    teach_page_cta_line = models.TextField(
        blank=True,
        default=DEFAULT_TEACH_PAGE_CTA_LINE,
        help_text=("The line under that headline on the bottom card. Plain text. Leave blank to show no line."),
    )
    teach_page_split_enabled = models.BooleanField(
        default=True,
        help_text="Show the Where the Money Goes section on the Host a Class page.",
    )
    teach_page_split_instructor_pct = models.PositiveSmallIntegerField(
        default=70,
        validators=[MaxValueValidator(100)],
        help_text="The host's share of a paid class, as a percentage.",
    )
    teach_page_split_space_pct = models.PositiveSmallIntegerField(
        default=20,
        validators=[MaxValueValidator(100)],
        help_text="Past Lives' share, as a percentage.",
    )
    teach_page_split_guild_pct = models.PositiveSmallIntegerField(
        default=10,
        validators=[MaxValueValidator(100)],
        help_text="The guild's share, as a percentage.",
    )
    teach_page_split_note = models.TextField(
        blank=True,
        default=DEFAULT_TEACH_PAGE_SPLIT_NOTE,
        help_text="The line under the split. Plain text. Leave blank to show no line.",
    )

    class Meta:
        verbose_name = "Class Settings"
        verbose_name_plural = "Class Settings"

    def __str__(self) -> str:
        return "Class Settings"

    def save(self, *args, **kwargs) -> None:
        self.pk = 1
        if ClassSettings.objects.filter(pk=1).exists():
            kwargs.pop("force_insert", None)
            kwargs["force_update"] = True
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "ClassSettings":
        obj, _created = cls.objects.get_or_create(
            pk=1,
            defaults={
                "liability_waiver_text": DEFAULT_LIABILITY_TEXT,
                "model_release_waiver_text": DEFAULT_MODEL_RELEASE_TEXT,
            },
        )
        return obj

    @classmethod
    def claim_window_start(cls) -> datetime:
        """The earliest a waitlisted person can have been told a spot opened and still have time to claim it."""
        return timezone.now() - timedelta(hours=cls.load().waitlist_claim_window_hours)

    # ── The Host a Class page ─────────────────────────────────────────────

    def teach_page_feature_cards(self) -> list[FeatureCard]:
        """The What You Get cards, parsed from ``teach_page_features``.

        One card per non-blank line, split on the FIRST colon so a description may
        contain colons of its own; a line with no colon is a title-only card. Icons
        come from :data:`TEACH_PAGE_FEATURE_ICONS` by position, wrapping past the
        end. An empty field yields an empty list, which hides the section.
        """
        cards: list[FeatureCard] = []
        for line in self.teach_page_features.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            title, _sep, description = stripped.partition(":")
            icon = TEACH_PAGE_FEATURE_ICONS[len(cards) % len(TEACH_PAGE_FEATURE_ICONS)]
            cards.append(FeatureCard(title=title.strip(), description=description.strip(), icon=icon))
        return cards

    @staticmethod
    def _teach_page_html(source: str) -> SafeString:
        """Render one of the page's prose fields, rich editor HTML or older Markdown, sanitized.

        ``render_page_content`` sniffs the stored value: editor HTML goes through
        ``sanitize_page_html`` and anything else through the member Markdown profile. Both
        strip scripts, inline styles, event handlers and any tag outside their allowlist and
        harden every link, so the result is safe to mark safe here rather than with ``|safe``
        on raw text in the template.
        """
        from membership.markdown import render_page_content

        return mark_safe(render_page_content(source, profile="member"))

    @property
    def teach_page_how_it_works_html(self) -> SafeString:
        """How It Works, rendered; the template numbers the list with CSS counters."""
        return self._teach_page_html(self.teach_page_how_it_works)

    @property
    def teach_page_expectations_html(self) -> SafeString:
        """What We Ask Of You, rendered."""
        return self._teach_page_html(self.teach_page_expectations)

    @property
    def teach_page_faq_html(self) -> SafeString:
        """Common Questions, rendered: each heading is a question."""
        return self._teach_page_html(self.teach_page_faq)

    def _teach_page_faq_parts(self) -> list[str]:
        """The SANITIZED Common Questions HTML split on its h2/h3 headings.

        Index 0 is whatever came before the first heading; after that the parts alternate
        question text, answer HTML. Splitting the sanitized output (never the raw field) is
        what keeps a script typed into a heading from ever reaching the page.
        """
        return re.split(r"<h[23]>(.*?)</h[23]>", str(self.teach_page_faq_html), flags=re.S)

    def teach_page_faq_items(self) -> list[FaqItem]:
        """Common Questions split into question and answer pairs for the accordion.

        Splits the SANITIZED HTML on its h2/h3 headings: each heading is a question and
        everything up to the next heading is its answer. Content before the first heading
        is the section's intro (``teach_page_faq_intro_html``). No headings means no
        items, and the template then renders the whole field as one block. A heading with
        no text, or one with nothing under it (two headings in a row, or the sanitizer
        repairing a heading nested in another), is skipped rather than shown as an empty item.
        """
        from core.html_sanitize import rich_html_to_text

        parts = self._teach_page_faq_parts()
        items: list[FaqItem] = []
        for question, answer in zip(parts[1::2], parts[2::2], strict=True):
            # strip_tags leaves entities (``&amp;``) behind; unescape so the template's own
            # autoescape is the only escaping the question text ever gets.
            text = unescape(strip_tags(question)).strip()
            body = answer.strip()
            # Quill writes an empty line as <p><br></p>, which survives the sanitizer but
            # says nothing; judge emptiness by the text left, the sanitizer's own test.
            if not text or not rich_html_to_text(body):
                continue
            items.append(FaqItem(question=text, answer_html=mark_safe(body)))
        return items

    @property
    def teach_page_faq_intro_html(self) -> SafeString:
        """Whatever the admin wrote above the first question, sanitized; empty when nothing."""
        return mark_safe(self._teach_page_faq_parts()[0].strip())


class InstructorResource(models.Model):
    """A link every instructor sees in the Instructor Resources card on their Teaching page.

    Admins keep the list under Class Settings: the review link, the release and liability
    forms, whatever instructors ask for next. The rows have no parent, because
    ``ClassSettings`` is a singleton and a key to it would carry nothing. ``sort_order`` is
    the row's place on the editor page; the editor renumbers it on every save.
    """

    label = models.CharField(max_length=100, help_text="The words instructors click, e.g. 'Leave a Google review'.")
    url = models.URLField(help_text="Where the link opens, in a new tab.")
    sort_order = models.PositiveIntegerField(
        default=0, help_text="Ascending; lower shows first. Set from the row's place on the editor page."
    )

    class Meta:
        ordering = ["sort_order", "pk"]

    def __str__(self) -> str:
        return self.label


class _DailyCountManager[CountT: models.Model](models.Manager[CountT]):
    """Adding one to a row that counts something per day."""

    def add_one(self, **row: Any) -> None:
        """Add one to the row ``row`` names, making it when it is the first; call inside a transaction."""
        counted = self.filter(**row)
        if counted.update(count=F("count") + 1):
            return
        try:
            with transaction.atomic():
                self.create(**row, count=1)
        except IntegrityError:  # another visitor wrote the day's first one meanwhile
            counted.update(count=F("count") + 1)


class CheckoutCountManager(_DailyCountManager["CheckoutCount"]):
    """Adding to the daily totals (#1937)."""

    def add(self, day: date_type, keys: Iterable[str], class_record_id: int) -> None:
        """Add one to each of ``keys`` on ``day``, and to the class's own count of each part, all of them or none.

        Callers pass the keys in the order :class:`CheckoutCount` lists them, so two visitors counted
        at once take the rows in the same order and never wait on each other in a circle.
        """
        keys = list(keys)
        with transaction.atomic():
            for key in keys:
                self.add_one(day=day, key=key)
            for key in keys:
                if key in CheckoutCount.Part.values:
                    ClassCheckoutCount.objects.add_one(day=day, part=key, class_record_id=class_record_id)

    def totals(self, first: date_type, last: date_type) -> dict[str, int]:
        """Each part's and reason's total from ``first`` to ``last``, both days included; one with none is absent."""
        rows = self.filter(day__gte=first, day__lte=last).order_by().values("key").annotate(total=Sum("count"))
        return {row["key"]: row["total"] for row in rows}

    def by_day(self, first: date_type, last: date_type) -> dict[date_type, dict[str, int]]:
        """Each day's totals from ``first`` to ``last``, both included; a day with none is absent."""
        days: dict[date_type, dict[str, int]] = {}
        for day, key, count in self.filter(day__gte=first, day__lte=last).values_list("day", "key", "count"):
            days.setdefault(day, {})[key] = count
        return days

    def began_on(self) -> date_type | None:
        """The first day anything was counted, None before that."""
        began: date_type | None = self.aggregate(began=Min("day"))["began"]
        return began


class CheckoutCount(models.Model):
    """How many visitors reached one part of the class sign-up form, or were stopped for one reason, on one day (#1937).

    A total and nothing else: no visitor, account or address is stored, here or beside it. What counts, and
    when, is ``classes/checkout_visits.py``; the report is ``hub/checkout_report.py``. The same parts
    counted for each class are :class:`ClassCheckoutCount`.
    """

    class Part(models.TextChoices):
        """The parts of a sign-up, in order."""

        OPENED = "opened", "Opened the checkout page"
        DETAILS = "details", "Your details"
        QUESTIONS = "questions", "Questions"
        WAIVER = "waiver", "Waiver"
        NEXT = "next", "Pressed Next"
        PAYMENT = "payment", "Payment page"
        SIGNED_UP = "signed_up", "Signed up"

    class Reason(models.TextChoices):
        """Why pressing Next did not go through."""

        NAME = "no_name", "Name missing"
        EMAIL = "bad_email", "Email missing or mistyped"
        EMAIL_REFUSED = "email_refused", "Email not accepted for this seat"
        OPTION = "no_option", "No price option picked"
        GUEST = "guest_details", "Another person's details missing"
        QUESTION = "no_answer", "A question not answered"
        DISCOUNT = "bad_discount", "Discount code not valid"
        SIGNATURE = "not_signed", "Waiver not signed"
        AGREEMENT = "not_ticked", "Waiver box not ticked"
        PHOTO = "photo_not_ticked", "Photo release box not ticked"
        FULL = "class_full", "Class filled up"
        CHANGED = "changed", "Price, seats or credit changed"
        OTHER = "other", "Something else"

    #: The part of the form each reason belongs to.
    REASON_PARTS: ClassVar[dict[str, str]] = {
        Reason.NAME: Part.DETAILS,
        Reason.EMAIL: Part.DETAILS,
        Reason.EMAIL_REFUSED: Part.DETAILS,
        Reason.OPTION: Part.DETAILS,
        Reason.GUEST: Part.DETAILS,
        Reason.QUESTION: Part.QUESTIONS,
        Reason.DISCOUNT: Part.QUESTIONS,
        Reason.SIGNATURE: Part.WAIVER,
        Reason.AGREEMENT: Part.WAIVER,
        Reason.PHOTO: Part.WAIVER,
        Reason.FULL: Part.NEXT,
        Reason.CHANGED: Part.NEXT,
        Reason.OTHER: Part.NEXT,
    }

    day = models.DateField(help_text="The day the visits counted here opened the form, in Portland time.")
    key = models.CharField(
        max_length=20,
        choices=[*Part.choices, *Reason.choices],
        help_text="The part of the form reached, or the reason Next did not go through.",
    )
    count = models.PositiveIntegerField(help_text="How many times that day. A total, never who.")

    objects = CheckoutCountManager()

    class Meta:
        ordering = ["-day", "key"]
        constraints = [models.UniqueConstraint(fields=["day", "key"], name="unique_checkout_count_day_key")]

    def __str__(self) -> str:
        return f"{self.get_key_display()} on {self.day}: {self.count}"


class ClassCheckoutCount(models.Model):
    """How many visitors reached one part of one class's sign-up form on one day (#1951).

    Beside :class:`CheckoutCount`, never in place of it: that one counts every class together since the first
    day, and stays whole when a class is deleted and these rows go with it. A total, so it names nobody.
    """

    day = models.DateField(help_text="The day the visits counted here opened the form, in Portland time.")
    part = models.CharField(
        max_length=20, choices=CheckoutCount.Part.choices, help_text="The part of the form reached."
    )
    class_record = models.ForeignKey(
        ClassRecord,
        on_delete=models.CASCADE,
        related_name="checkout_counts",
        help_text="The class whose form it was, on any of its dates.",
    )
    count = models.PositiveIntegerField(help_text="How many visitors that day. A total, never who.")

    objects = _DailyCountManager["ClassCheckoutCount"]()

    class Meta:
        ordering = ["-day", "class_record", "part"]
        constraints = [
            models.UniqueConstraint(fields=["day", "part", "class_record"], name="unique_class_checkout_count")
        ]

    def __str__(self) -> str:
        return f"{self.class_record}, {self.get_part_display()} on {self.day}: {self.count}"
