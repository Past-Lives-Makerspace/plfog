"""One ``/sitemap.xml`` per host (#1259), built on Django's sitemaps framework.

Each surface lists only its own indexable pages, on the host the request came in on, so the
classes, tours, guilds and members hosts each hand a search engine their own map:

- classes: the catalog, every Class Type page and each class with a date to book (#1260, #1615);
  instructor pages are noindex and left out (#1614);
- tours: the booking page at the root;
- guilds: the directory and every guild it lists;
- members: upcoming published events and the published, listed Help guides.

``lastmod`` is the row's ``updated_at`` where the row has one (classes and events).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.sitemaps import Sitemap
from django.urls import reverse

if TYPE_CHECKING:
    from datetime import datetime

    from django.contrib.sites.models import Site
    from django.contrib.sites.requests import RequestSite
    from django.db.models import QuerySet

    from classes.models import Category, ClassRecord
    from membership.models import CommunityEvent, Guild, WikiArticle


class HostSitemap(Sitemap):
    """A sitemap whose URLs sit on the host the request came in on, not the ``Site`` row's domain."""

    def __init__(self, host: str) -> None:
        self.host = host

    def get_domain(self, site: Site | RequestSite | None = None) -> str:
        """The request's host, so each surface's map names its own host."""
        return self.host


class PathsSitemap(HostSitemap):
    """Fixed pages, given as paths."""

    def __init__(self, host: str, paths: list[str]) -> None:
        super().__init__(host)
        self.paths = paths

    def items(self) -> list[str]:
        return self.paths

    def location(self, item: str) -> str:
        return item


class ClassTypeSitemap(HostSitemap):
    """Every Class Type page the catalog links: those with a class to book (#1261); any other one is empty."""

    def items(self) -> QuerySet[Category]:
        from classes.models import Category

        return Category.with_classes_to_book().order_by("pk")

    def location(self, item: Category) -> str:
        return reverse("classes:public_category", kwargs={"slug": item.slug})


class ClassSitemap(HostSitemap):
    """Every class page search should know: each class with a date to book (#1260, #1615).

    One entry per class at its permanent address. A Retired class, one marked No longer offered
    and one with no run open to book now (every date past, or a hidden demo) are left out; it
    comes back on its own once a run with a date to come is published. ``lastmod`` is its most
    recently edited public run's.
    """

    def items(self) -> QuerySet[ClassRecord]:
        from django.db.models import Max, Q

        from classes.models import ClassOffering, ClassRecord

        # A date to book now (#1615) is the rule the page's robots tag reads; it also follows the
        # demo switch, which the stored state does not.
        records = ClassRecord.with_date_to_book().filter(
            state__in=[ClassRecord.State.SCHEDULED, ClassRecord.State.BETWEEN_RUNS], no_longer_offered=False
        )
        # Only a public run's edit dates the page; a draft or private run is not on it.
        shown = Q(
            runs__status__in=[ClassOffering.Status.PUBLISHED, ClassOffering.Status.ARCHIVED], runs__is_private=False
        )
        return records.annotate(last_run_edit=Max("runs__updated_at", filter=shown)).order_by("pk")

    def location(self, item: ClassRecord) -> str:
        return reverse("classes:public_class_detail", kwargs={"slug": item.slug})

    def lastmod(self, item: ClassRecord) -> datetime:
        return item.last_run_edit  # type: ignore[attr-defined]  # the annotation above


class GuildSitemap(HostSitemap):
    """Every guild the public directory lists."""

    def items(self) -> QuerySet[Guild]:
        from membership.models import Guild

        return Guild.objects.directory().exclude(slug="").order_by("pk")

    def location(self, item: Guild) -> str:
        return reverse("hub_guild_detail", kwargs={"slug": item.slug})


class EventSitemap(HostSitemap):
    """Every published event that has not ended, a repeating series included."""

    def items(self) -> QuerySet[CommunityEvent]:
        from membership.models import CommunityEvent

        return CommunityEvent.objects.published().upcoming().order_by("pk")

    def location(self, item: CommunityEvent) -> str:
        return reverse("hub_event_detail", kwargs={"pk": item.pk})

    def lastmod(self, item: CommunityEvent) -> datetime:
        return item.updated_at


class HelpSitemap(HostSitemap):
    """Every published Help guide that is listed, while the Help page is on."""

    def items(self) -> QuerySet[WikiArticle]:
        from core.models import SiteConfiguration
        from membership.help_content import UNLISTED_SLUGS
        from membership.models import WikiArticle

        if not SiteConfiguration.load().help_page_enabled:
            return WikiArticle.objects.none()
        return (
            WikiArticle.objects.published().exclude(slug__in=UNLISTED_SLUGS).select_related("category").order_by("pk")
        )

    def location(self, item: WikiArticle) -> str:
        return item.get_absolute_url()


def sitemaps_for(surface: str, host: str) -> dict[str, Any]:
    """The sections of ``surface``'s sitemap, every URL on ``host``.

    Raises:
        KeyError: for a surface with no sitemap (signage never reaches here: its allowlist
            does not include the view).
    """
    sections: dict[str, dict[str, Any]] = {
        "public": {
            "catalog": PathsSitemap(host, [reverse("classes:public_list")]),
            "class_types": ClassTypeSitemap(host),
            "classes": ClassSitemap(host),
        },
        "tours": {"tours": PathsSitemap(host, ["/"])},
        "guilds": {
            "directory": PathsSitemap(host, [reverse("hub_guild_directory")]),
            "guilds": GuildSitemap(host),
        },
        "members": {"events": EventSitemap(host), "help": HelpSitemap(host)},
    }
    return sections[surface]
