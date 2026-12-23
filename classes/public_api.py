"""What the public classes API answers (#1756): the classes pastlives.space draws in its own design.

Every answer is built from what the portal's public class, Class Type and instructor pages already
show, and from the same rules: ``registration_open()`` says what is open for sign up, ``listed()``
leaves out a class marked No longer offered as the catalog does, ``catalog_key`` makes one entry per
class, and ``public()`` (under both) keeps drafts, private classes and hidden demo content out. No
email, phone, contact handle, sign-up name or count beyond seats left appears anywhere here.

Sign up never happens through the API: each run carries the absolute address of its register page
on the classes host, where checkout, waivers, waitlists and source attribution work as they do for
the portal's own links.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.urls import reverse
from django.utils import timezone

from classes.grouping import catalog_key
from classes.models import Category, ClassOffering, ClassOfferingQuerySet, ClassRecord
from classes.templatetags.classes_tags import strip_date_suffix
from core.html_sanitize import render_rich_body
from core.models import SiteConfiguration
from core.urls_util import book_absolute_url

if TYPE_CHECKING:
    from datetime import datetime

    from django.http import HttpRequest

    from membership.models import Guild, Member


def open_runs() -> ClassOfferingQuerySet:
    """Every run open for sign up that a public listing may show, soonest first, ready to serialize.

    One query for the runs and one each for their sessions, instructors and extra Class Types,
    however many there are.
    """
    return (
        ClassOffering.objects.registration_open()
        .listed()
        .select_related("category__guild", "class_record")
        .prefetch_related("sessions", "instructor_rows", "also_listed_under", "price_options")
    )


def runs_by_class(runs: ClassOfferingQuerySet) -> list[list[ClassOffering]]:
    """The runs grouped one list per class as the catalog groups them, dated classes first.

    Each list keeps ``registration_open()``'s soonest first order, so its first run is the class's
    soonest. Book-any-time classes come after every dated one; ``sorted`` is stable, so each half
    keeps its order, as the homepage feed orders them.
    """
    groups: dict[str, list[ClassOffering]] = {}
    for run in runs:
        groups.setdefault(catalog_key(run), []).append(run)
    return sorted(groups.values(), key=lambda group: group[0].is_flexible)


def attach_spots(runs: list[ClassOffering]) -> None:
    """Set ``spots_left`` on each run from one query: seats left, or None for a flexible run."""
    spots = ClassOffering.objects.filter(pk__in=[run.pk for run in runs]).spots_remaining_map()
    for run in runs:
        run.spots_left = spots[run.pk]  # type: ignore[attr-defined]


def absolute_url(request: HttpRequest, url: str) -> str:
    """A photo's address as the feed gives it: absolute, on the host that answered when stored as a path."""
    return request.build_absolute_uri(url)


def _when(moment: datetime | None) -> str | None:
    """ISO 8601 in Pacific time, with its offset, or None."""
    return None if moment is None else timezone.localtime(moment).isoformat()


def _class_slug(run: ClassOffering) -> str:
    return str(run.register_kwargs["class_slug"])


def _photo(request: HttpRequest, run: ClassOffering) -> dict[str, str] | None:
    """The photo a class's card and banner show: its own hero, else its Class Type's, else None."""
    if run.hero_image_url:
        return {
            "url": absolute_url(request, run.hero_image_url),
            "alt": strip_date_suffix(run.title),
            "position": run.card_object_position,
        }
    return _category_photo(request, run.category)


def _category_photo(request: HttpRequest, category: Category) -> dict[str, str] | None:
    if not category.hero_image:
        return None
    return {
        "url": absolute_url(request, category.hero_image.url),
        "alt": category.name,
        "position": category.hero_object_position,
    }


def _category_ref(category: Category) -> dict[str, str]:
    return {"name": category.name, "slug": category.slug}


def _guild_ref(guild: Guild | None) -> dict[str, str] | None:
    """The guild a Class Type belongs to, as the class page's "Supported by" card names it."""
    if guild is None:
        return None
    return {"name": guild.name, "slug": guild.slug, "about": guild.about}


def _public_instructor(member: Member) -> bool:
    """Whether the member has a public instructor page: a slug, and active (``public_instructor``'s 404 rule)."""
    from membership.models import Member as MemberModel

    return bool(member.instructor_slug) and member.status == MemberModel.Status.ACTIVE


def _instructor_url(member: Member) -> str:
    return book_absolute_url(reverse("classes:public_instructor", kwargs={"slug": member.instructor_slug}))


def _sessions(run: ClassOffering) -> list[Any]:
    """A dated run's sessions in order, from the prefetch; none for a flexible run, whatever rows it still carries."""
    if run.is_flexible:
        return []
    return sorted(run.sessions.all(), key=lambda session: session.starts_at)


def class_card(request: HttpRequest, runs: list[ClassOffering]) -> dict[str, Any]:
    """One class in the open classes list: its card, as its soonest open run shows it.

    Each run must carry ``spots_left`` (:func:`attach_spots`).
    """
    run = runs[0]
    sessions = _sessions(run)
    return {
        "slug": _class_slug(run),
        "title": strip_date_suffix(run.title),
        "subtitle": run.subtitle,
        "url": run.public_url,
        "image": _photo(request, run),
        "category": _category_ref(run.category),
        "instructors": [member.public_name for member in run.instructor_list],
        "price_cents": run.lowest_price_cents,
        "sale_price_cents": run.lowest_sale_price_cents,
        "has_price_options": run.has_price_options,
        "flexible": run.is_flexible,
        "flexible_window": run.flexible_window_label,
        "starts_at": _when(sessions[0].starts_at) if sessions else None,
        "ends_at": _when(sessions[0].ends_at) if sessions else None,
        # As the homepage feed counts them: a book-any-time class is one session.
        "sessions": len(sessions) if sessions else 1,
        "spots_left": run.spots_left,  # type: ignore[attr-defined]
        "sold_out": all(other.spots_left == 0 for other in runs),  # type: ignore[attr-defined]
        "open_runs": len(runs),
    }


def run_entry(run: ClassOffering, *, registration_enabled: bool) -> dict[str, Any]:
    """One open run of a class: its dates, price, seats and the register page that books it.

    A full run's register link opens the waitlist, as the class page's does. With class
    registration switched off site wide the link is None, where the page says "Registration
    unavailable". ``run`` must carry ``spots_left``.
    """
    spots_left: int | None = run.spots_left  # type: ignore[attr-defined]
    sold_out = spots_left == 0
    sessions = _sessions(run)
    register_url = None
    if registration_enabled:
        register_url = book_absolute_url(run.register_path) + ("?waitlist=1" if sold_out else "")
    return {
        "id": run.pk,
        "starts_at": _when(sessions[0].starts_at) if sessions else None,
        "ends_at": _when(sessions[-1].ends_at) if sessions else None,
        "sessions": [{"starts_at": _when(s.starts_at), "ends_at": _when(s.ends_at)} for s in sessions],
        "series": run.is_series,
        "flexible": run.is_flexible,
        "flexible_window": run.flexible_window_label,
        "price_cents": run.lowest_price_cents,
        "sale_price_cents": run.lowest_sale_price_cents,
        "price_options": [
            {
                "name": choice.name,
                "price_cents": choice.price_cents,
                "sale_price_cents": choice.sale_price_cents,
                "people": choice.people,
                "included": choice.included,
            }
            for choice in run.price_choices
        ],
        "sale_label": run.sale_savings_display,
        "capacity": None if run.is_flexible else run.capacity,
        "people_per_signup": run.people_per_signup,
        "spots_left": spots_left,
        "sold_out": sold_out,
        "waitlist_open": sold_out,
        "registration_closes_at": _when(run.registration_closes_at),
        "minimum_signups": run.minimum_signups if run.shows_minimum_signups else None,
        "register_url": register_url,
    }


def class_detail(request: HttpRequest, record: ClassRecord) -> dict[str, Any] | None:
    """Everything the class page shows about one class, with every run open for sign up; None to 404.

    None when the class has no public run (a draft, private or hidden demo class) or is Retired,
    whose page sends visitors to its Class Type instead. The run its page is built from
    (``ClassRecord.page_run``) supplies the words and photos.
    """
    content = record.page_run()
    if content is None or record.state == ClassRecord.State.RETIRED:
        return None
    runs = list(open_runs().filter(class_record=record))
    attach_spots(runs)
    registration_enabled = SiteConfiguration.load().class_registration_enabled
    return {
        "slug": record.slug,
        "title": strip_date_suffix(content.title),
        "subtitle": content.subtitle,
        "url": content.public_url,
        "description_html": render_rich_body(content.description),
        "image": _photo(request, content),
        "gallery": [{**shot, "url": absolute_url(request, shot["url"])} for shot in content.gallery_display_images],
        "category": _category_ref(content.category),
        "guild": _guild_ref(content.category.guild),
        "instructors": [
            {
                "name": member.public_name,
                "photo": absolute_url(request, member.display_photo.url) if member.display_photo else None,
                "bio": member.instructor_bio,
                "profile_url": _instructor_url(member) if _public_instructor(member) else None,
            }
            for member in content.instructor_list
        ],
        "prerequisites": content.prerequisites,
        "materials_included": content.materials_included,
        "materials_to_bring": content.materials_to_bring,
        "safety_requirements": content.safety_requirements,
        "age_minimum": content.age_minimum,
        "age_note": content.age_guardian_note if content.age_minimum else "",
        "flexible": content.is_flexible,
        "flexible_booking": content.flexible_booking_line if content.is_flexible else "",
        "flexible_note": content.flexible_note if content.is_flexible else "",
        "runs": [run_entry(run, registration_enabled=registration_enabled) for run in runs],
    }


def categories(request: HttpRequest) -> list[dict[str, Any]]:
    """Every Class Type the catalog shows, with how many classes are open in each.

    A class counts once under its own Class Type and once under each it is also listed under
    (#1375), as the catalog's counts do. Hidden demo Class Types are left out.
    """
    keys: dict[int, set[str]] = {}
    for run in open_runs():
        for category_id in {run.category_id, *(extra.pk for extra in run.also_listed_under.all())}:
            keys.setdefault(category_id, set()).add(catalog_key(run))
    rows = Category.objects.select_related("guild").exclude(**ClassOfferingQuerySet.hidden_demo_category_lookup())
    return [
        {
            "name": category.name,
            "slug": category.slug,
            "url": book_absolute_url(reverse("classes:public_category", kwargs={"slug": category.slug})),
            "guild": _guild_ref(category.guild),
            "image": _category_photo(request, category),
            "open_classes": len(keys.get(category.pk, ())),
        }
        for category in rows
    ]


def instructors(request: HttpRequest) -> list[dict[str, Any]]:
    """Every instructor with a public page who teaches a class open for sign up, by name.

    Name, photo and teaching bio as the public instructor page shows them, never the contact
    links it also shows, and one entry per open class they teach, soonest first.
    """
    teaching: dict[int, tuple[Member, dict[str, dict[str, str]]]] = {}
    for run in open_runs():
        for member in run.instructor_list:
            if not _public_instructor(member):
                continue
            _, classes = teaching.setdefault(member.pk, (member, {}))
            classes.setdefault(
                catalog_key(run),
                {"slug": _class_slug(run), "title": strip_date_suffix(run.title), "url": run.public_url},
            )
    ordered = sorted(teaching.values(), key=lambda entry: entry[0].public_name.casefold())
    return [
        {
            "name": member.public_name,
            "slug": member.instructor_slug,
            "url": _instructor_url(member),
            "photo": absolute_url(request, member.display_photo.url) if member.display_photo else None,
            "bio": member.instructor_bio,
            "classes": list(classes.values()),
        }
        for member, classes in ordered
    ]
