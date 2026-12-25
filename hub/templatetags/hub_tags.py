from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django import template
from django.utils.html import conditional_escape
from django.utils.safestring import SafeString, mark_safe

from core.phone import tel_number
from core.reports import money
from hub.back_nav import BackNav
from hub.back_nav import back_nav as decide_back_nav
from membership.logos import logo_prefix_for

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from classes.models import ClassOffering
    from hub.calendar_entries import CalendarChip
    from hub.forms import SlotSpaceForm
    from membership.models import Guild, Member, OrientationAvailabilityBlock, OrientationSlot, OrientationType
    from membership.orientation_pricing import OrientationPrice

register = template.Library()


@register.simple_tag(takes_context=True)
def active_nav(context: dict[str, Any], *args: str | int) -> str:
    """Return 'active' if the current URL matches any of the given URL names.

    Examples:
        {% active_nav 'hub_guild_voting' %}
        {% active_nav 'hub_guild_detail' guild.slug %}
        {% active_nav 'hub_tab_detail' 'hub_tab_history' %}
    """
    request = context.get("request")
    if request is None:
        return ""
    from django.urls import NoReverseMatch, get_resolver, reverse

    # Args are a mix of URL *names* and reverse *args* (a pk or a slug). Type can't tell
    # a name from a slug — both are strings — so ask the resolver: a registered pattern
    # name is a name; anything else (e.g. "ceramics-guild") is a reverse arg.
    reverse_dict = get_resolver().reverse_dict
    url_names: list[str] = []
    reverse_args: list[Any] = []
    for arg in args:
        if isinstance(arg, str) and arg in reverse_dict:
            url_names.append(arg)
        else:
            reverse_args.append(arg)

    for name in url_names:
        try:
            target = reverse(name, args=reverse_args)
        except NoReverseMatch:
            continue
        if request.path == target:
            return "active"
    return ""


@register.simple_tag(takes_context=True)
def back_nav(context: dict[str, Any]) -> BackNav:
    """The hub's Back control for this page (#1762): whether it shows, and its no-history parent.

    Example:
        {% back_nav as back %}{% if back.show %}<a href="{{ back.url }}">Back</a>{% endif %}
    """
    request = context.get("request")
    if request is None:
        return BackNav(show=False, url="")
    return decide_back_nav(request.path, getattr(request, "urlconf", None))


@register.simple_tag(takes_context=True)
def active_path(context: dict[str, Any], prefix: str) -> str:
    """Return 'active' when the current path starts with ``prefix``.

    The path-prefix companion to :func:`active_nav`, which can only match a reversible URL
    exactly. A section whose inner pages carry a pk (``/kiln/12/``) cannot be reversed
    without that pk, so its nav entry has always matched by prefix instead — this puts that
    test behind ``as`` so it can be handed to an include, which an inline ``{% if %}`` cannot.

    Examples:
        {% active_path '/kiln/' as kiln_active %}
    """
    request = context.get("request")
    if request is None:
        return ""
    return "active" if request.path.startswith(prefix) else ""


@register.filter
def get_item(dictionary: dict, key: str) -> Any:
    """Look up a key in a dict: {{ my_dict|get_item:key }}"""
    return dictionary.get(str(key))


@register.filter
def price_at(section: dict[str, Any], time: OrientationSlot | OrientationAvailabilityBlock | None) -> OrientationPrice:
    """What the section's member pays for its orientation at a slot, an open window or a custom time (#1856).

    The model's one rule. ``section`` is one of ``hub.views._orientation_sections``, which already
    knows whether the orientation is the member's first (``is_new``), so a page of times costs no query.

    Usage: ``{% with price=sec|price_at:slot %}{{ price.label }}{% endwith %}``; ``sec|price_at:None``
    is a custom time.
    """
    orientation_type: OrientationType = section["type"]
    return orientation_type.price_at(time, is_new=section["is_new"])


@register.filter
def is_public(member: Any, field_name: str) -> bool:
    """Return whether a member has marked the given directory field as public.

    Usage: ``{% if member|is_public:"phone" %}…{% endif %}``
    """
    if member is None:
        return False
    return bool(member.is_public(field_name))


@register.filter
def tel_href(phone: str) -> str:
    """``phone`` as the number part of a ``tel:`` link; see :func:`core.phone.tel_number`."""
    return tel_number(phone)


@register.filter
def name_for(member: Member, user: Any) -> str:
    """``member``'s name as ``user`` may see it: what members see (``display_name``) for a signed in viewer,
    else the public name, so a page signed out visitors also reach never shows a legal name."""
    return member.display_name if getattr(user, "is_authenticated", False) else member.public_name


@register.filter
def instructors_for(offering: ClassOffering, user: Any) -> str:
    """``offering``'s instructor line as ``user`` may see it, by the same rule as :func:`name_for`."""
    return offering.instructor_names if getattr(user, "is_authenticated", False) else offering.public_instructor_names


@register.filter
def initials(name: str) -> str:
    """The first letter of the first two words of ``name``, upper-cased: "Lee Mendelsohn" → "LM".

    ``Member.initials`` reads the linked auth user and is blank for a member with no login,
    which a leadership card cannot show, so the cards work from the display name instead.
    A token that is only punctuation ("Sam / Samuel Rook") is skipped, not counted.
    """
    words = [word for word in name.split() if word[0].isalnum()]
    return "".join(word[0].upper() for word in words[:2])


@register.filter
def email_breaks(address: str) -> SafeString:
    """``address`` with a line-break opportunity after its ``@``.

    A leadership card is half a phone screen wide, and an address has no space to wrap on,
    so without this the browser breaks it mid-word. With a ``<wbr>`` it wraps as ``name@``
    over ``domain`` instead. The address is escaped first; only the ``<wbr>`` is trusted.
    """
    return mark_safe(conditional_escape(address).replace("@", "@<wbr>"))


@register.simple_tag(takes_context=True)
def has_active_guild(context: dict[str, Any], guilds: QuerySet[Guild]) -> bool:
    """Return True if the current page is a guild detail page."""
    request = context.get("request")
    if request is None:
        return False
    from django.urls import reverse

    for guild in guilds:
        if request.path == reverse("hub_guild_detail", args=[guild.slug]):
            return True
    return False


@register.filter
def by_kind(contacts: Any, kind: str) -> list[Any]:
    """Filter a list or queryset of MemberContact by their `kind`."""
    if not contacts:
        return []
    return [c for c in contacts if c.kind == kind]


@register.filter
def guild_logo_prefix(name: str) -> str | None:
    """Map a guild name string to its logo prefix, through the one shared name map."""
    return logo_prefix_for(name)


@register.filter
def required_fields(form: Any) -> str:
    """The names of a form's required, visible fields, space separated, for a formset row's completeness test.

    Formset rows render without the ``required`` attribute (Django switches it off so a blank
    extra row never blocks a submit), so the autosave script reads this instead to tell a half
    typed new row, posted as rendered and skipped, from a complete one that saves. Hidden fields
    (the row's ``id``, a parent key, a sort order with a default) are left out.
    """
    return " ".join(
        name
        for name, field in form.fields.items()
        if field.required and getattr(field.widget, "input_type", None) != "hidden"
    )


@register.filter
def calendar_day(event: Any) -> Any:
    """The local date a calendar grid draws ``event`` on, so the list beside it names the same day.

    ``{{ event|calendar_day|date:"D, M j" }}``. See :func:`hub.calendar_entries.calendar_day`:
    an all-day row stored at UTC midnight keeps the date it names instead of the evening before.
    """
    from hub.calendar_entries import calendar_day as day_of

    return day_of(event)


@register.filter
def calendar_kind(event: Any) -> str:
    """What a Calendar tab item is, by its source: "Event", "Class", "Orientation" or "Reservation" (#512).

    The label of its :class:`hub.calendar_entries.CalendarKind`. Only the Calendar tab asks
    (``calendar_kinds``): a tour reuses the ``reservation`` source and must never read as one.
    """
    from hub.calendar_entries import KIND_BY_SOURCE

    return str(KIND_BY_SOURCE[event.source].label)


@register.simple_tag
def calendar_chip(event: Any, calendar_tab: bool) -> CalendarChip:
    """The legend chips ``event`` answers to: whose, what and Google on the Calendar tab (#512), else its source_key.

    A tag, not a filter: the calendars that never set ``calendar_kinds`` pass it unset, which a
    filter argument refuses and a tag argument reads as blank.
    """
    from hub.calendar_entries import CalendarChip

    return CalendarChip.on_calendar_tab(event) if calendar_tab else CalendarChip.single(event)


@register.filter
def changelog_date(value: str) -> str:
    """A changelog entry's ``YYYY-MM-DD`` as the portal writes dates: ``Oct 7, 2026`` (#709).

    Entries carry the date as text (``changelog.d/`` and ``changelog/history.json``); both are
    validated as ISO dates, so anything else raises rather than showing members a raw string.
    """
    from datetime import date

    day = date.fromisoformat(value)
    return f"{day:%b} {day.day}, {day.year}"


@register.filter
def report_money(cents: int) -> str:
    """Cents as a report page writes dollars (#1856): "$1,240", "$12.50", and "$0" for nothing."""
    return money(cents)


@register.simple_tag
def slot_space_form(slot: OrientationSlot) -> SlotSpaceForm:
    """The space still open form for one row of the guild's Upcoming Times list (#512 part 4)."""
    from hub.forms import SlotSpaceForm

    return SlotSpaceForm.for_slot(slot)
