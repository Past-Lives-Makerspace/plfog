"""BDD specs: a class can be listed under a second Class Type (#1375).

Picture Framing is a Woodworking class the Art Framing guild shares. Listed under Art Framing too,
it shows wherever Art Framing or its guild lists classes, exactly once, while everything that
decides who owns it (review, editing, billing scope) stays with Woodworking. Assertions anchor on
factory strings and markup no changelog entry could carry (STANDARDS.md section 8).
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.scope import PaymentsScope
from classes.factories import (
    READY_DESCRIPTION,
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
)
from classes.forms import ClassOfferingForm, TeachClassOfferingForm, TeachPublishedClassForm
from classes.models import Category, ClassApproval, ClassOffering, Registration
from core.models import SiteConfiguration
from hub.calendar_entries import guild_calendar_entries
from hub.forms import GuildEditForm
from hub.views import _guild_pulse
from membership.models import Guild, Member
from membership.signage import _guild_next_item
from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

TITLE = "Qzx Picture Framing"


@pytest.fixture
def woodworking() -> Category:
    return CategoryFactory(name="Qzx Woodworking", slug="qzx-woodworking", guild=GuildFactory(name="Qzx Wood Guild"))


@pytest.fixture
def art_framing() -> Category:
    return CategoryFactory(name="Qzx Art Framing", slug="qzx-art-framing", guild=GuildFactory(name="Qzx Frame Guild"))


def _joint_class(woodworking: Category, art_framing: Category, **traits: object) -> ClassOffering:
    """A published Woodworking class with one session a week out, also listed under Art Framing."""
    traits.setdefault("status", ClassOffering.Status.PUBLISHED)
    traits.setdefault("published_at", timezone.now())
    offering = ClassOfferingFactory(title=TITLE, slug="qzx-picture-framing", category=woodworking, **traits)
    starts = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    offering.also_listed_under.set([art_framing])
    return ClassOffering.objects.get(pk=offering.pk)


def _catalog(client: Client, **params: str) -> str:
    response = client.get(reverse("classes:public_list"), params)
    assert response.status_code == 200
    return response.content.decode()


def _member_client(client: Client, username: str) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pw")  # the signal links an active Member
    client.login(username=username, password="pw")
    return user.member


def describe_the_edit_forms():
    @pytest.mark.parametrize("form_class", [ClassOfferingForm, TeachClassOfferingForm])
    def it_offers_every_other_class_type_on_the_composer(form_class, woodworking, art_framing):
        offering = ClassOfferingFactory(category=woodworking)
        field = form_class(instance=offering).fields["also_listed_under"]
        assert field.label == "Also listed under"
        assert art_framing in field.queryset
        assert woodworking not in field.queryset

    def it_offers_them_on_the_live_class_form(woodworking, art_framing):
        offering = ClassOfferingFactory(category=woodworking, status=ClassOffering.Status.PUBLISHED)
        field = TeachPublishedClassForm(instance=offering).fields["also_listed_under"]
        assert list(field.queryset) == list(Category.objects.exclude(pk=woodworking.pk))

    def it_offers_every_class_type_on_a_new_class(woodworking, art_framing):
        field = ClassOfferingForm().fields["also_listed_under"]
        assert {woodworking, art_framing} <= set(field.queryset)

    def it_saves_the_extra_listing_from_the_live_class_form(woodworking, art_framing):
        offering = _joint_class(woodworking, art_framing)
        offering.also_listed_under.clear()
        data = {
            "title": offering.title,
            "category": str(woodworking.pk),
            "also_listed_under": [str(art_framing.pk)],
            "price_cents": "50.00",
            "capacity": "6",
            "minimum_signups": "",
            "description": offering.description,
        }
        form = TeachPublishedClassForm(data=data, instance=offering)
        assert form.is_valid(), form.errors
        form.save()
        assert list(offering.also_listed_under.all()) == [art_framing]

    def it_drops_the_main_class_type_from_the_extra_listings(woodworking, art_framing):
        form = ClassOfferingForm()
        form.cleaned_data = {"category": art_framing, "also_listed_under": [woodworking, art_framing]}
        assert form.clean_also_listed_under() == [woodworking]

    def it_keeps_the_picks_when_class_type_itself_failed(woodworking, art_framing):
        form = ClassOfferingForm()
        form.cleaned_data = {"also_listed_under": [art_framing]}
        assert form.clean_also_listed_under() == [art_framing]

    def it_renders_collapsed_with_the_picked_class_types_as_chips(woodworking, art_framing):
        from django.template.loader import render_to_string

        offering = _joint_class(woodworking, art_framing)
        html = render_to_string(
            "classes/_components/also_listed_under_field.html", {"form": ClassOfferingForm(instance=offering)}
        )
        assert "data-also-listed-edit>Edit</button>" in html
        assert f"x-cloak>{art_framing.name}</span>" not in html
        assert f'value="{art_framing.pk}" id="id_also_listed_under_' in html
        assert "checked>" in html

    def it_renders_open_after_a_save_that_failed_on_it(woodworking):
        from django.template.loader import render_to_string

        form = ClassOfferingForm(data={"also_listed_under": ["999999"]})
        form.is_valid()
        html = render_to_string("classes/_components/also_listed_under_field.html", {"form": form})
        assert "data-also-listed-edit>Done</button>" in html
        assert 'class="pl-field-error"' in html


def describe_the_catalog():
    def it_lists_the_class_under_its_extra_class_type(client, woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        assert TITLE in _catalog(client, category=art_framing.slug)

    def it_still_lists_it_under_its_main_class_type(client, woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        assert TITLE in _catalog(client, category=woodworking.slug)

    def it_lists_it_on_the_extra_class_type_page(client, woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        response = client.get(reverse("classes:public_category", kwargs={"slug": art_framing.slug}))
        assert response.status_code == 200
        assert TITLE in response.content.decode()

    def it_lists_it_under_the_extra_guild(client, woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        assert TITLE in _catalog(client, guild=art_framing.guild.slug)

    def it_leaves_it_out_of_an_unrelated_class_type(client, woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        other = CategoryFactory(name="Qzx Ceramics", slug="qzx-ceramics")
        assert TITLE not in _catalog(client, category=other.slug)

    def it_shows_one_card_whatever_it_is_listed_under(client, woodworking, art_framing):
        offering = _joint_class(woodworking, art_framing)
        offering.also_listed_under.add(
            CategoryFactory(name="Qzx Painting", slug="qzx-painting", guild=art_framing.guild)
        )
        for params in ({}, {"guild": art_framing.guild.slug}, {"category": art_framing.slug}):
            response = client.get(reverse("classes:public_list"), params)
            assert [group.members for group in response.context["page_obj"]] == [[offering]]

    def it_counts_the_class_once_under_each_class_type(client, woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        categories = {
            cat.pk: cat.class_count for cat in client.get(reverse("classes:public_list")).context["categories"]
        }
        assert categories[art_framing.pk] == 1
        assert categories[woodworking.pk] == 1

    def it_links_the_extra_class_type_and_lists_it_in_the_sitemap(woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        assert set(Category.with_classes_to_book()) == {woodworking, art_framing}


def describe_the_demo_gate():
    @pytest.fixture
    def demo_type() -> Category:
        return CategoryFactory(name="[DEMO] Qzx Framing", slug="demo-qzx-framing", guild=GuildFactory(name="Qzx Demo"))

    def it_hides_a_demo_extra_listing_while_demo_classes_are_hidden(client, woodworking, demo_type):
        _joint_class(woodworking, demo_type)
        assert not SiteConfiguration.load().display_demo_classes
        assert TITLE not in _catalog(client, category=demo_type.slug)
        assert TITLE not in _catalog(client, guild=demo_type.guild.slug)
        assert demo_type not in Category.with_classes_to_book()

    def it_shows_it_once_demo_classes_show(client, woodworking, demo_type):
        _joint_class(woodworking, demo_type)
        SiteConfiguration.objects.filter(pk=SiteConfiguration.load().pk).update(display_demo_classes=True)
        assert TITLE in _catalog(client, category=demo_type.slug)
        assert demo_type in Category.with_classes_to_book()

    def it_keeps_the_other_extra_listings_of_a_class_with_a_demo_one(client, woodworking, art_framing, demo_type):
        offering = _joint_class(woodworking, art_framing)
        offering.also_listed_under.add(demo_type)
        assert TITLE in _catalog(client, category=art_framing.slug)


def describe_the_guild_page():
    def it_lists_the_class_on_the_extra_guilds_page(client, woodworking, art_framing):
        _member_client(client, "qzx-frame-viewer")
        offering = _joint_class(woodworking, art_framing)
        response = client.get(reverse("hub_guild_detail", args=[art_framing.guild.slug]))
        assert offering.register_path.encode() in response.content
        assert b'hub-badge">1 current class<' in response.content

    def it_puts_its_sessions_on_the_extra_guilds_calendar_once(woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        today = timezone.localdate()
        entries = guild_calendar_entries(art_framing.guild, today, today + timedelta(days=14))
        assert [entry.title for entry in entries if entry.source == "classes"] == [TITLE]

    def it_shows_in_the_extra_guilds_pulse(woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        assert [item["text"] for item in _guild_pulse(art_framing.guild)] == [f"New class: {TITLE}"]

    def it_is_the_extra_guilds_next_item_on_the_lobby_slide(woodworking, art_framing):
        _joint_class(woodworking, art_framing)
        soonest = _guild_next_item(art_framing.guild, timezone.now())
        assert soonest is not None and soonest[1] == TITLE

    def it_can_be_the_extra_guilds_featured_class(woodworking, art_framing):
        offering = _joint_class(woodworking, art_framing)
        guild = Guild.objects.get(pk=art_framing.guild.pk)
        assert list(GuildEditForm(instance=guild).fields["featured_class"].queryset) == [offering]


def describe_ownership_stays_with_the_main_class_type():
    @pytest.fixture
    def leads(woodworking: Category, art_framing: Category) -> tuple[Member, Member]:
        wood_lead, frame_lead = InstructorFactory(), InstructorFactory()
        Guild.objects.filter(pk=woodworking.guild.pk).update(guild_lead=wood_lead)
        Guild.objects.filter(pk=art_framing.guild.pk).update(guild_lead=frame_lead)
        return wood_lead, frame_lead

    def it_asks_only_the_main_guilds_lead_to_review(woodworking, art_framing, leads):
        wood_lead, frame_lead = leads
        offering = _joint_class(
            woodworking,
            art_framing,
            status=ClassOffering.Status.DRAFT,
            published_at=None,
            description=READY_DESCRIPTION,
        )
        offering.submit_for_review()
        roles = list(ClassApproval.objects.filter(class_offering=offering).values_list("role", flat=True))
        assert roles == [ClassApproval.Role.GUILD_LEAD]
        assert list(ClassOffering.objects.awaiting_guild_lead(wood_lead)) == [offering]
        assert not ClassOffering.objects.awaiting_guild_lead(frame_lead).exists()

    def it_does_not_let_the_extra_guilds_lead_edit_it(woodworking, art_framing, leads):
        wood_lead, frame_lead = leads
        offering = _joint_class(woodworking, art_framing)
        assert Member.objects.get(pk=wood_lead.pk).can_edit_class(offering)
        assert not Member.objects.get(pk=frame_lead.pk).can_edit_class(offering)

    def it_keeps_its_registrations_out_of_the_extra_guilds_billing_scope(woodworking, art_framing):
        offering = _joint_class(woodworking, art_framing)
        registration = RegistrationFactory(class_offering=offering)
        everyone = Registration.objects.all()
        frame_scope = PaymentsScope(everything=False, guild_ids=frozenset({art_framing.guild.pk}))
        wood_scope = PaymentsScope(everything=False, guild_ids=frozenset({woodworking.guild.pk}))
        assert not frame_scope.restrict("class", everyone).exists()
        assert list(wood_scope.restrict("class", everyone)) == [registration]


def describe_a_new_run_or_copy():
    def it_keeps_the_extra_listing_on_a_new_run(woodworking, art_framing):
        run = _joint_class(woodworking, art_framing).duplicate_as_new_run()
        assert list(run.also_listed_under.all()) == [art_framing]

    def it_keeps_the_extra_listing_on_a_copy(woodworking, art_framing):
        copy = _joint_class(woodworking, art_framing).duplicate()
        assert list(copy.also_listed_under.all()) == [art_framing]
