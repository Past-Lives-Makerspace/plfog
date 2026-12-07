"""BDD specs for the Eventbrite tab on Manage this class (#725 part 2).

Every Eventbrite call goes to the :class:`FakeEventbrite` the listing specs use, so an empty
``calls`` list is the proof nothing reached Eventbrite.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils.html import escape

from classes.factories import ClassOfferingFactory, InstructorFactory, RegistrationFactory, UserFactory
from classes.models import ClassOffering
from core.integrations.eventbrite import EVENTBRITE_RULE_PARTS, EventbriteClient, EventbriteSync, estimate_fee_cents
from membership.models import AdminCapability, Member
from tests.classes.eventbrite_listing_spec import (
    _INCLUDED,
    _KATE,
    _REFUSAL,
    FakeEventbrite,
    _described,
    _listed,
    _opted_in,
)
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def eventbrite() -> Iterator[FakeEventbrite]:
    fake = FakeEventbrite()
    with patch.object(EventbriteClient, "from_settings", return_value=fake):
        yield fake


State = ClassOffering.EventbriteSyncState
Stage = ClassOffering.EventbriteStage
_ARTS, _JEWELRY, _HOBBIES, _DIY = "105", "5014", "119", "19003"


def _admin() -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username="eb-tab-admin", email="eb-tab-admin@example.com")
    member = user.member
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    member.sync_user_permissions()
    return user


def _instructor() -> Member:
    MembershipPlanFactory()
    return InstructorFactory(user=UserFactory(username="eb-tab-teacher@example.com"), instructor_slug="eb-tab-t")


def _live(**kwargs: Any) -> ClassOffering:
    """A live fixed class with nothing on Eventbrite yet."""
    return ClassOfferingFactory(**{"ready": True, "status": ClassOffering.Status.PUBLISHED, **kwargs})


def _url(name: str, offering: ClassOffering) -> str:
    return reverse(f"classes:teach_class_eventbrite{name}", kwargs={"pk": offering.pk})


def _tab(client: Client, offering: ClassOffering) -> str:
    response = client.get(_url("", offering))
    assert response.status_code == 200
    return response.content.decode()


def _taken_down(**kwargs: Any) -> ClassOffering:
    return _listed(
        **{
            "eventbrite_published": True,
            "eventbrite_sync_state": State.ENDED,
            "eventbrite_sync_error": EventbriteSync.TAKEN_DOWN,
            **kwargs,
        }
    )


def describe_the_stage():
    @pytest.mark.parametrize(
        ("fields", "stage"),
        [
            ({}, Stage.OFF),
            ({"eventbrite_enabled": True, "eventbrite_rules_agreed_at": None}, Stage.NEEDS_AGREEMENT),
            ({"eventbrite_enabled": True}, Stage.QUEUED),
            ({"eventbrite_enabled": True, "eventbrite_sync_state": State.PENDING}, Stage.QUEUED),
            ({"eventbrite_enabled": True, "eventbrite_sync_state": State.LISTED}, Stage.QUEUED),
            (
                {"eventbrite_enabled": True, "eventbrite_sync_state": State.LISTED, "eventbrite_published": True},
                Stage.LISTED,
            ),
            ({"eventbrite_enabled": True, "eventbrite_sync_state": State.FAILED}, Stage.FAILED),
            (
                {"eventbrite_sync_state": State.ENDED, "eventbrite_sync_error": EventbriteSync.TAKEN_DOWN},
                Stage.TAKEN_DOWN,
            ),
            (
                {
                    "eventbrite_enabled": True,
                    "eventbrite_rules_agreed_at": None,
                    "eventbrite_sync_state": State.ENDED,
                    "eventbrite_sync_error": EventbriteSync.TAKEN_DOWN,
                },
                Stage.TAKEN_DOWN,
            ),
            ({"eventbrite_sync_state": State.ENDED, "eventbrite_sync_error": EventbriteSync.STILL_UP}, Stage.OFF),
        ],
    )
    def it_reads_where_the_class_stands(fields: dict[str, Any], stage: ClassOffering.EventbriteStage):
        assert ClassOfferingFactory(**fields).eventbrite_stage == stage

    def it_knows_an_eventbrite_order_from_plfogs_own_records():
        offering = _live()
        RegistrationFactory(class_offering=offering)

        assert offering.holds_eventbrite_orders is False
        RegistrationFactory(class_offering=offering, eventbrite_order_id="ord-1")
        assert offering.holds_eventbrite_orders is True


def describe_who_sees_the_tab():
    def it_shows_the_tab_to_an_admin_and_the_instructor_on_a_live_fixed_class(client: Client):
        instructor = _instructor()
        offering = _live(instructor=instructor)
        tab = f'href="{_url("", offering)}"'

        client.force_login(instructor.user)
        assert tab in client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()
        client.force_login(_admin())
        assert tab in client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()

    @pytest.mark.parametrize(
        "fields",
        [
            {"status": ClassOffering.Status.DRAFT},
            {"status": ClassOffering.Status.PENDING},
            {"scheduling_model": ClassOffering.SchedulingModel.FLEXIBLE},
        ],
    )
    def it_has_no_tab_on_a_class_that_is_not_live_or_is_flexible(client: Client, fields: dict[str, Any]):
        offering = _live(**fields)
        client.force_login(_admin())

        overview = client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()

        assert f'href="{_url("", offering)}"' not in overview
        assert client.get(_url("", offering)).status_code == 404

    def it_has_no_tab_for_a_reviewer_who_cannot_edit(client: Client):
        offering = _live(instructor=_instructor())
        reviewer = UserFactory(username="eb-tab-reviewer@example.com")
        AdminCapability.objects.create(member=reviewer.member, capability=AdminCapability.Capability.CLASS_APPROVER)
        client.force_login(reviewer)

        overview = client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()

        assert ">Overview<" in overview
        assert f'href="{_url("", offering)}"' not in overview
        for name in ("", "_submit", "_settings", "_off"):
            assert client.post(_url(name, offering)).status_code == 404

    def it_takes_posts_only_on_the_actions(client: Client):
        offering = _live()
        client.force_login(_admin())

        for name in ("_submit", "_settings", "_off"):
            assert client.get(_url(name, offering)).status_code == 405


def describe_the_tab_page():
    @pytest.fixture(autouse=True)
    def _integration_on(eventbrite: FakeEventbrite) -> None:
        """The site-wide switch is on, so the tab can act."""

    @pytest.fixture
    def admin(client: Client) -> Client:
        client.force_login(_admin())
        return client

    def it_offers_validate_and_a_hidden_submit_on_a_class_not_on_eventbrite(admin: Client):
        offering = _live()

        html = _tab(admin, offering)

        assert 'data-eventbrite-stage="off"' in html
        assert "pl-lifecycle-badge--completed" in html
        assert '<div class="pl-eb-callout pl-eb-callout--info" data-eventbrite-rules>' in html
        assert "<li>Discount codes</li>" in html
        assert f'hx-post="{reverse("classes:teach_class_eventbrite_check", kwargs={"pk": offering.pk})}"' in html
        assert "Validate Listing for Eventbrite</button>" in html
        assert 'data-eventbrite-submit x-show="ebPassed" x-cloak>Submit Listing to Eventbrite</button>' in html
        assert "ebPassed: false" in html
        assert "data-eventbrite-save" not in html
        assert "data-eventbrite-off" not in html
        assert "data-eventbrite-published" not in html
        assert "data-eventbrite-fees" in html

    def it_shows_a_queued_class_with_save_and_off(admin: Client):
        offering = _live(eventbrite_enabled=True)

        html = _tab(admin, offering)

        assert 'data-eventbrite-stage="queued"' in html
        assert "pl-lifecycle-badge--awaiting_admin" in html
        assert "data-eventbrite-save" in html
        assert "data-eventbrite-off" in html

    def it_shows_a_listed_class_with_the_published_switch_and_the_no_orders_modal(admin: Client):
        offering = _listed(eventbrite_published=True)

        html = _tab(admin, offering)

        assert 'data-eventbrite-stage="listed"' in html
        assert '<span aria-hidden="true">&#10003;</span> Listed on Eventbrite</span>' in html
        assert "data-eventbrite-published" in html
        assert "$dispatch(&#x27;open-confirm&#x27;, &#x27;eventbrite-unpublish&#x27;)" in html
        assert "Unpublish from Eventbrite?" in html
        assert "The event goes back to a draft on Eventbrite and nobody can buy a ticket there." in html
        assert f'action="{_url("_off", offering)}"' in html
        assert "data-eventbrite-validate" not in html
        assert "data-eventbrite-submit" not in html
        assert "data-eventbrite-save" in html

    def it_offers_the_close_sales_copy_once_eventbrite_holds_orders(admin: Client):
        offering = _listed(eventbrite_published=True)
        RegistrationFactory(class_offering=offering, eventbrite_order_id="ord-1")

        html = _tab(admin, offering)

        assert "Close sales on Eventbrite?" in html
        assert "Eventbrite keeps the page up while it holds orders, but nobody can buy a ticket there." in html
        assert '<h2 class="pl-modal__title">Unpublish from Eventbrite?</h2>' not in html

    def it_shows_a_failure_with_its_reason(admin: Client):
        offering = _listed(eventbrite_sync_state=State.FAILED, eventbrite_sync_error=f"{_REFUSAL} Title: x")

        html = _tab(admin, offering)

        assert 'data-eventbrite-stage="failed"' in html
        assert "pl-lifecycle-badge--cancelled" in html
        assert f"data-eventbrite-sync>Failed: {_REFUSAL} Title: x</p>" in html
        assert "Validate Listing for Eventbrite" in html

    def it_shows_a_taken_down_event_with_no_switch_no_validate_and_no_submit(admin: Client):
        offering = _taken_down()

        html = _tab(admin, offering)

        assert 'data-eventbrite-stage="taken_down"' in html
        assert "data-eventbrite-taken-down>Eventbrite took this listing down. plfog won't submit it again.</p>" in html
        assert "data-eventbrite-published" not in html
        assert "data-eventbrite-validate" not in html
        assert "data-eventbrite-settings" not in html
        assert "data-eventbrite-sync-button" not in html
        assert "data-eventbrite-off" in html

    def it_shows_a_class_on_without_an_agreement_as_needing_one_with_off(admin: Client):
        offering = _live(eventbrite_enabled=True, eventbrite_rules_agreed_at=None)

        html = _tab(admin, offering)

        assert 'data-eventbrite-stage="needs_agreement"' in html
        assert "data-eventbrite-awaiting>" in html
        assert "Validate Listing for Eventbrite" in html
        assert "data-eventbrite-off" in html


def describe_the_tabs_sections():
    """The tab laid out in sections: Status, Eventbrite's Rules, Fees, Listing Settings, Turn Off."""

    @pytest.fixture(autouse=True)
    def _integration_on(eventbrite: FakeEventbrite) -> None:
        """The site-wide switch is on, so the tab can act."""

    @pytest.fixture
    def admin(client: Client) -> Client:
        client.force_login(_admin())
        return client

    def it_puts_the_sections_in_order_split_by_dividers(admin: Client):
        html = _tab(admin, _live(eventbrite_enabled=True))

        titles = [
            ">Status</h4>",
            ">Eventbrite's Rules</h4>",
            ">Fees</h4>",
            ">Listing Settings</h4>",
            "data-eventbrite-off",
        ]
        assert [html.index(title) for title in titles] == sorted(html.index(title) for title in titles)
        assert html.count('<hr class="pl-eb-divider">') == 4

    def it_lists_every_rule_and_bolds_the_takedown(admin: Client):
        html = _tab(admin, _live())

        for item in EVENTBRITE_RULE_PARTS.items:
            assert f"<li>{escape(item)}</li>" in html
        assert f"<strong>{EVENTBRITE_RULE_PARTS.lead}</strong>" in html
        assert f'<p class="pl-eb-rules__warn"><strong>{escape(EVENTBRITE_RULE_PARTS.takedown)}</strong></p>' in html

    def it_bolds_the_rates(admin: Client):
        html = _tab(admin, _live())

        assert "Eventbrite charges <strong>3.7% + $1.79</strong> per ticket, plus <strong>2.9%</strong> payment" in html

    def it_works_both_fee_choices_at_the_class_price(admin: Client):
        offering = _live(price_cents=8000)
        fee = estimate_fee_cents(8000)

        html = _tab(admin, offering)

        # $80: the $4.75 service fee and $2.32 processing make up the $7.07 estimate.
        assert fee == 707
        assert "At this class's price of $80:" in html
        buyer = html[html.index('data-eventbrite-fee="buyer"') : html.index('data-eventbrite-fee="included"')]
        included = html[html.index('data-eventbrite-fee="included"') : html.index("data-eventbrite-settings")]
        assert "Buyer pays it on top</p>" in buyer
        assert "<dt>Eventbrite fee</dt><dd>+ $4.75</dd>" in buyer
        assert "<dt>Processing</dt><dd>+ $2.32</dd>" in buyer
        assert "<dt>Buyer pays</dt><dd>about $87.07</dd>" in buyer
        assert "<dt>Class receives</dt><dd>$80</dd>" in buyer
        assert "Included in my price</p>" in included
        assert "<dt>Eventbrite fee</dt><dd>&minus; $4.75</dd>" in included
        assert "<dt>Buyer pays</dt><dd>$80</dd>" in included
        assert "<dt>Class receives</dt><dd>about $72.93</dd>" in included

    def it_points_the_fee_select_at_the_fees_section(admin: Client):
        html = _tab(admin, _live())

        assert "The Fees section above shows what each choice means." in html
        assert "On a $50 ticket" not in html

    def it_shows_a_listed_class_the_fees_but_not_the_rules(admin: Client):
        html = _tab(admin, _listed(eventbrite_published=True))

        assert "data-eventbrite-fees" in html
        assert "data-eventbrite-rules" not in html

    def it_works_the_fees_at_the_sale_price_during_a_sale(admin: Client):
        offering = _live(price_cents=8000, sale_enabled=True, sale_kind=ClassOffering.SaleKind.PERCENT, sale_percent=25)

        html = _tab(admin, offering)

        # $80 at 25% off sells at $60: 3.7% is $2.22 plus $1.79, and the $5.75 estimate leaves $1.74 processing.
        assert (offering.sale_price_cents, estimate_fee_cents(6000)) == (6000, 575)
        assert "At this class's sale price of $60:" in html
        assert "<dt>Ticket price</dt><dd>$60</dd>" in html
        assert "<dt>Eventbrite fee</dt><dd>+ $4.01</dd>" in html
        assert "<dt>Processing</dt><dd>+ $1.74</dd>" in html
        assert "<dt>Buyer pays</dt><dd>about $65.75</dd>" in html
        assert "<dt>Class receives</dt><dd>about $54.25</dd>" in html
        assert "$80" not in html[html.index("data-eventbrite-fees") : html.index("data-eventbrite-settings")]

    def it_says_a_free_class_carries_no_fee_instead_of_the_cards(admin: Client):
        html = _tab(admin, _live(price_cents=0))

        assert (
            "data-eventbrite-fee-free>Tickets to this class are free, and free tickets carry no Eventbrite fee.</p>"
            in html
        )
        assert "data-eventbrite-fee=" not in html
        assert "price of" not in html[html.index("data-eventbrite-fees") : html.index("data-eventbrite-settings")]

    def it_says_the_fee_is_more_than_a_price_below_it(admin: Client):
        html = _tab(admin, _live(price_cents=100))

        fees = html[html.index("data-eventbrite-fees") : html.index("data-eventbrite-settings")]
        assert "<dt>Class receives</dt><dd>Nothing</dd>" in fees
        assert "data-eventbrite-fee-over>The fee is more than this price" in fees
        assert "$-" not in fees
        assert "Free" not in fees

    def it_shows_no_fees_on_a_taken_down_event(admin: Client):
        assert "data-eventbrite-fees" not in _tab(admin, _taken_down())

    def it_shows_a_waiting_sync_as_an_info_callout_and_agreement_as_a_warning(admin: Client):
        waiting = _tab(admin, _listed(eventbrite_published=True, eventbrite_sync_state=State.PENDING))
        unagreed = _tab(admin, _live(eventbrite_enabled=True, eventbrite_rules_agreed_at=None))

        assert '<p class="pl-eb-callout pl-eb-callout--info" data-eventbrite-sync>' in waiting
        assert '<p class="pl-eb-callout pl-eb-callout--warn" data-eventbrite-awaiting>' in unagreed

    def it_loads_the_tabs_stylesheet(admin: Client):
        assert "css/eventbrite-tab" in _tab(admin, _live())


def describe_submit():
    @pytest.fixture
    def instructor_client(client: Client) -> tuple[Client, Member]:
        instructor = _instructor()
        client.force_login(instructor.user)
        return client, instructor

    def it_agrees_switches_on_saves_the_category_and_lists_in_the_request(
        eventbrite: FakeEventbrite, instructor_client: tuple[Client, Member]
    ):
        client, instructor = instructor_client
        offering = _live(instructor=instructor)
        data = {
            "eventbrite_fee_payer": ClassOffering.EventbriteFeePayer.INCLUDED,
            "eventbrite_category": _HOBBIES,
            "eventbrite_subcategory": _DIY,
        }

        response = client.post(_url("_submit", offering), data)

        assert response.status_code == 302
        assert response["Location"] == _url("", offering)
        offering.refresh_from_db()
        assert offering.eventbrite_enabled is True
        assert offering.eventbrite_rules_agreed_by == instructor.user
        assert offering.eventbrite_rules_agreed_at is not None
        assert (offering.eventbrite_category, offering.eventbrite_subcategory) == (_HOBBIES, _DIY)
        assert offering.eventbrite_fee_payer == ClassOffering.EventbriteFeePayer.INCLUDED
        assert "publish" in eventbrite.names()
        assert offering.eventbrite_sync_state == State.LISTED

    def it_records_the_agreement_for_a_class_on_without_one(
        eventbrite: FakeEventbrite, instructor_client: tuple[Client, Member]
    ):
        client, instructor = instructor_client
        offering = _live(instructor=instructor, eventbrite_enabled=True, eventbrite_rules_agreed_at=None)

        client.post(_url("_submit", offering), {})

        offering.refresh_from_db()
        assert offering.eventbrite_rules_agreed_by == instructor.user
        assert offering.eventbrite_stage == Stage.LISTED

    def it_keeps_the_first_agreement_on_a_second_submit(
        eventbrite: FakeEventbrite, instructor_client: tuple[Client, Member]
    ):
        client, instructor = instructor_client
        first = UserFactory()
        offering = _live(instructor=instructor, eventbrite_enabled=True, eventbrite_rules_agreed_by=first)

        client.post(_url("_submit", offering), {})

        offering.refresh_from_db()
        assert offering.eventbrite_rules_agreed_by == first
        assert offering.eventbrite_stage == Stage.LISTED

    def it_refuses_a_failing_class_and_changes_nothing(
        eventbrite: FakeEventbrite, instructor_client: tuple[Client, Member]
    ):
        client, instructor = instructor_client
        offering = _described(_live(instructor=instructor), f"<p>{_KATE}</p>")

        response = client.post(_url("_submit", offering), {"eventbrite_category": _ARTS})

        assert response.status_code == 200
        html = response.content.decode()
        assert "data-eventbrite-refusal" in html
        assert "Description: payment outside the ticket: “paid at the session”, “cash”, “venmo”" in html
        assert eventbrite.calls == []
        offering.refresh_from_db()
        assert (offering.eventbrite_enabled, offering.eventbrite_rules_agreed_at, offering.eventbrite_category) == (
            False,
            None,
            "",
        )

    def it_refuses_a_mismatched_category_pair(eventbrite: FakeEventbrite, instructor_client: tuple[Client, Member]):
        client, instructor = instructor_client
        offering = _live(instructor=instructor)

        response = client.post(
            _url("_submit", offering), {"eventbrite_category": _ARTS, "eventbrite_subcategory": _DIY}
        )

        assert response.status_code == 200
        assert "Pick a subcategory from the chosen Eventbrite category." in response.content.decode()
        assert eventbrite.calls == []

    def it_never_submits_a_taken_down_event_again(eventbrite: FakeEventbrite, instructor_client: tuple[Client, Member]):
        client, instructor = instructor_client
        offering = _taken_down(instructor=instructor)

        response = client.post(_url("_submit", offering), {}, follow=True)

        assert "Eventbrite took this listing down, so plfog does not submit it again." in response.content.decode()
        assert eventbrite.calls == []
        offering.refresh_from_db()
        assert offering.eventbrite_sync_state == State.ENDED

    def it_passes_with_the_ready_badge_shown(eventbrite: FakeEventbrite, instructor_client: tuple[Client, Member]):
        client, instructor = instructor_client
        offering = _described(_live(instructor=instructor), f"<p>{_INCLUDED}</p>")

        response = client.post(_url("_submit", offering), {}, follow=True)

        assert "Submitted to Eventbrite: Listed on Eventbrite." in response.content.decode()


def describe_save_settings():
    def it_saves_the_fee_and_category_and_queues_the_push(eventbrite: FakeEventbrite, client: Client):
        offering = _listed(eventbrite_published=True)
        client.force_login(_admin())

        response = client.post(
            _url("_settings", offering),
            {"eventbrite_fee_payer": ClassOffering.EventbriteFeePayer.INCLUDED, "eventbrite_category": _ARTS},
        )

        assert response.status_code == 302
        offering.refresh_from_db()
        assert (offering.eventbrite_fee_payer, offering.eventbrite_category) == (
            ClassOffering.EventbriteFeePayer.INCLUDED,
            _ARTS,
        )
        assert offering.eventbrite_sync_state == State.PENDING
        assert eventbrite.calls == []

    def it_refuses_a_mismatched_pair(eventbrite: FakeEventbrite, client: Client):
        offering = _listed(eventbrite_published=True)
        client.force_login(_admin())

        response = client.post(
            _url("_settings", offering), {"eventbrite_category": _ARTS, "eventbrite_subcategory": _DIY}
        )

        assert response.status_code == 200
        offering.refresh_from_db()
        assert offering.eventbrite_category == ""


def describe_taking_a_class_off_eventbrite():
    def it_unpublishes_a_listed_class_through_the_end_path(eventbrite: FakeEventbrite, client: Client):
        offering = _listed(eventbrite_published=True)
        client.force_login(_admin())

        response = client.post(_url("_off", offering))

        assert response.status_code == 302
        assert eventbrite.names() == ["get_event", "update_ticket_class", "unpublish"]
        offering.refresh_from_db()
        assert (offering.eventbrite_enabled, offering.eventbrite_published) == (False, False)
        assert offering.eventbrite_sync_state == State.ENDED
        assert offering.eventbrite_stage == Stage.OFF

    def it_closes_sales_and_keeps_the_page_up_when_eventbrite_holds_orders(eventbrite: FakeEventbrite, client: Client):
        from core.integrations.eventbrite import EventbriteError

        eventbrite.fail["unpublish"] = EventbriteError("has orders", 400)
        offering = _listed(eventbrite_published=True)
        RegistrationFactory(class_offering=offering, eventbrite_order_id="ord-1")
        client.force_login(_admin())

        client.post(_url("_off", offering))

        offering.refresh_from_db()
        assert offering.eventbrite_enabled is False
        assert offering.eventbrite_sync_error == EventbriteSync.STILL_UP

    def it_unqueues_a_class_with_nothing_on_eventbrite_without_a_call(eventbrite: FakeEventbrite, client: Client):
        offering = _live(eventbrite_enabled=True)
        client.force_login(_admin())

        client.post(_url("_off", offering))

        offering.refresh_from_db()
        assert eventbrite.calls == []
        assert offering.eventbrite_enabled is False
        assert offering.eventbrite_rules_agreed_at is not None  # the agreement is kept

    def it_leaves_a_taken_down_event_alone(eventbrite: FakeEventbrite, client: Client):
        offering = _taken_down(eventbrite_rules_agreed_at=None)
        client.force_login(_admin())

        client.post(_url("_off", offering))

        offering.refresh_from_db()
        assert eventbrite.calls == []
        assert (offering.eventbrite_enabled, offering.eventbrite_sync_state) == (False, State.ENDED)
        assert offering.eventbrite_stage == Stage.TAKEN_DOWN

    def it_is_a_404_on_a_class_that_is_not_live(eventbrite: FakeEventbrite, client: Client):
        offering = _opted_in()
        client.force_login(_admin())

        assert client.post(_url("_off", offering)).status_code == 404
        offering.refresh_from_db()
        assert offering.eventbrite_enabled is True


def describe_a_listed_class_that_is_waiting_or_failing():
    """Fix round 1: an event live on Eventbrite reads Listed whatever a pending edit or failed push says."""

    @pytest.fixture(autouse=True)
    def _integration_on(eventbrite: FakeEventbrite) -> None:
        """The site-wide switch is on."""

    @pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
    def it_reads_listed_under_a_pending_edit_or_a_failed_push(state: ClassOffering.EventbriteSyncState):
        assert _listed(eventbrite_published=True, eventbrite_sync_state=state).eventbrite_stage == Stage.LISTED

    def it_keeps_the_switch_and_the_modal_after_a_description_edit_and_offers_no_unconfirmed_off(client: Client):
        offering = _listed(eventbrite_published=True)
        _described(offering, "<p>A hands-on class, edited.</p>").mark_eventbrite_edit_saved()
        offering.refresh_from_db()
        assert offering.eventbrite_sync_state == State.PENDING
        client.force_login(_admin())

        html = _tab(client, offering)

        assert 'data-eventbrite-stage="listed"' in html
        assert "data-eventbrite-published" in html
        assert '<h2 class="pl-modal__title">Unpublish from Eventbrite?</h2>' in html
        assert "data-eventbrite-sync>Waiting to sync: your changes are saved" in html
        assert "data-eventbrite-off" not in html


def describe_the_tab_while_eventbrite_is_off_site_wide():
    """Fix round 1: with the site-wide switch off, the tab is read only."""

    def it_shows_the_badge_and_the_note_and_nothing_to_press(client: Client):
        offering = _listed(eventbrite_published=True)
        client.force_login(_admin())

        html = _tab(client, offering)

        assert 'data-eventbrite-stage="listed"' in html
        assert "data-eventbrite-site-off>Eventbrite is turned off site-wide.</p>" in html
        for marker in (
            "data-eventbrite-validate",
            "data-eventbrite-submit",
            "data-eventbrite-published",
            "data-eventbrite-off",
            "data-eventbrite-settings",
            "data-eventbrite-sync-button",
        ):
            assert marker not in html

    def it_refuses_every_action(client: Client):
        offering = _live(eventbrite_enabled=True)
        client.force_login(_admin())

        for name in ("_submit", "_settings", "_off"):
            assert client.post(_url(name, offering)).status_code == 404
        offering.refresh_from_db()
        assert offering.eventbrite_enabled is True


def describe_a_class_off_the_catalog_that_eventbrite_still_has():
    """Fix round 1: a cancelled class whose listing could not be ended keeps the tab for admins, with Sync."""

    def _cancelled_still_up() -> ClassOffering:
        return _listed(
            instructor=_instructor(),
            status=ClassOffering.Status.CANCELLED,
            eventbrite_enabled=False,
            eventbrite_published=True,
            eventbrite_sync_state=State.ENDED,
            eventbrite_sync_error=EventbriteSync.STILL_UP,
        )

    def it_shows_an_admin_the_state_and_sync_and_nothing_else(eventbrite: FakeEventbrite, client: Client):
        offering = _cancelled_still_up()
        client.force_login(_admin())

        html = _tab(client, offering)

        assert f"data-eventbrite-sync>Ended on Eventbrite. {EventbriteSync.STILL_UP}" in html
        assert "data-eventbrite-sync-button" in html
        assert "data-eventbrite-validate" not in html
        assert "data-eventbrite-settings" not in html
        assert client.post(_url("_off", offering)).status_code == 404

    def it_keeps_the_tab_from_the_instructor(eventbrite: FakeEventbrite, client: Client):
        offering = _cancelled_still_up()
        client.force_login(offering.instructor.user)

        assert client.get(_url("", offering)).status_code == 404

    def it_has_no_tab_on_a_cancelled_class_eventbrite_never_had(eventbrite: FakeEventbrite, client: Client):
        offering = _live(status=ClassOffering.Status.CANCELLED)
        client.force_login(_admin())

        assert client.get(_url("", offering)).status_code == 404


def describe_a_takedown_nobody_has_seen():
    """Fix round 1: class 675's shape (published, sync pending, Eventbrite reads draft) gets one read and no write."""

    def _unseen(**kwargs: Any) -> ClassOffering:
        return _listed(eventbrite_published=True, eventbrite_sync_state=State.PENDING, **kwargs)

    def it_records_the_takedown_on_submit_without_a_write(eventbrite: FakeEventbrite):
        eventbrite.read_status = "draft"
        offering = _unseen(eventbrite_rules_agreed_at=None)

        offering.submit_to_eventbrite(_admin())

        assert eventbrite.names() == ["get_event"]
        offering.refresh_from_db()
        assert (offering.eventbrite_sync_state, offering.eventbrite_sync_error) == (
            State.ENDED,
            EventbriteSync.TAKEN_DOWN,
        )
        assert offering.eventbrite_stage == Stage.TAKEN_DOWN

    def it_records_the_takedown_on_take_off_without_a_write(eventbrite: FakeEventbrite):
        eventbrite.read_status = "draft"
        offering = _unseen()

        offering.take_off_eventbrite()

        assert eventbrite.names() == ["get_event"]
        offering.refresh_from_db()
        assert offering.eventbrite_stage == Stage.TAKEN_DOWN


def describe_the_tabs_refusal_wording():
    def it_tells_the_tab_to_fix_in_edit_and_validate_again(eventbrite: FakeEventbrite, client: Client):
        offering = _described(_live(), f"<p>{_KATE}</p>")
        client.force_login(_admin())
        url = reverse("classes:teach_class_eventbrite_check", kwargs={"pk": offering.pk})

        tab = client.post(url, {"from_tab": "1"}).content.decode()
        composer = client.post(url, {}).content.decode()

        assert f"<p>{EventbriteSync.TAB_REFUSAL}</p>" in tab
        assert (
            EventbriteSync.TAB_REFUSAL
            == "Eventbrite would take this listing down. Fix these in Edit, then validate again."
        )
        assert f"<p>{_REFUSAL}</p>" in composer

    def it_uses_it_on_a_refused_submit_too(eventbrite: FakeEventbrite, client: Client):
        offering = _described(_live(), f"<p>{_KATE}</p>")
        client.force_login(_admin())

        html = client.post(_url("_submit", offering), {}).content.decode()

        assert f"<p>{EventbriteSync.TAB_REFUSAL}</p>" in html


def describe_sales_on_eventbrite():
    """#1438: what the daily check read of the listing, on the tab."""

    def it_leaves_the_section_out_for_a_class_with_no_event(client: Client):
        client.force_login(_admin())

        assert "data-eventbrite-insight" not in _tab(client, _live())

    def it_says_a_listing_not_checked_yet_is_read_once_a_day(client: Client):
        client.force_login(_admin())

        html = _tab(client, _listed(eventbrite_published=True))

        assert "data-eventbrite-insight" in html
        assert (
            "data-eventbrite-unchecked>Not checked yet. plfog reads this listing from Eventbrite once a day.</p>"
            in html
        )
        assert 'data-tile="placed"' not in html
        assert "data-eventbrite-listing-link" not in html  # the status line already links a listed class

    def it_shows_the_status_the_counts_the_newest_order_and_the_last_check(client: Client):
        from datetime import UTC, datetime

        offering = _listed(
            eventbrite_published=True,
            eventbrite_status=ClassOffering.EventbriteEventStatus.LIVE,
            eventbrite_placed_orders=4,
            eventbrite_attendees=6,
            eventbrite_cancelled_orders=9,
            eventbrite_newest_order_at=datetime(2026, 12, 3, 20, 15, tzinfo=UTC),
            eventbrite_checked_at=datetime(2026, 12, 4, 14, 0, tzinfo=UTC),
        )
        client.force_login(_admin())

        html = _tab(client, offering)

        assert 'data-eventbrite-status="live">Live</span>' in html
        assert 'data-total="placed">4</span>' in html
        assert 'data-total="attendees">6</span>' in html
        assert 'data-total="cancelled">9</span>' in html
        assert "data-eventbrite-newest>Dec 3, 2026, 12:15 PM</dd>" in html
        assert "data-eventbrite-checked>Dec 4, 2026, 6:00 AM</dd>" in html
        assert "data-eventbrite-down" not in html

    def it_says_none_yet_with_no_order(client: Client):
        from django.utils import timezone

        offering = _listed(eventbrite_status="live", eventbrite_checked_at=timezone.now())
        client.force_login(_admin())

        assert "data-eventbrite-newest>None yet</dd>" in _tab(client, offering)

    def it_flags_a_published_listing_eventbrite_reads_as_a_draft_and_links_it(client: Client):
        from django.utils import timezone

        offering = _listed(
            eventbrite_published=True,
            eventbrite_sync_state=State.FAILED,
            eventbrite_status="draft",
            eventbrite_checked_at=timezone.now(),
        )
        client.force_login(_admin())

        html = _tab(client, offering)

        assert "data-eventbrite-down>Eventbrite shows this listing as a draft" in html
        assert 'pl-lifecycle-badge--cancelled" data-eventbrite-status="draft">Draft</span>' in html
        assert (
            'href="https://www.eventbrite.com/e/ev-9" target="_blank" rel="noopener" data-eventbrite-listing-link'
            in html
        )

    def it_flags_a_published_listing_deleted_on_eventbrite(client: Client):
        from django.utils import timezone

        offering = _listed(eventbrite_published=True, eventbrite_status="deleted", eventbrite_checked_at=timezone.now())
        client.force_login(_admin())

        html = _tab(client, offering)

        assert "data-eventbrite-down>Eventbrite no longer has this listing" in html
        assert 'pl-lifecycle-badge--cancelled" data-eventbrite-status="deleted">Deleted on Eventbrite</span>' in html

    def it_leaves_the_flag_to_the_taken_down_callout_once_the_sync_has_seen_it(client: Client):
        from django.utils import timezone

        offering = _taken_down(eventbrite_status="draft", eventbrite_checked_at=timezone.now())
        client.force_login(_admin())

        html = _tab(client, offering)

        assert "data-eventbrite-taken-down" in html
        assert "data-eventbrite-down" not in html

    @pytest.mark.parametrize(
        ("status", "badge", "label"),
        [
            ("started", "upcoming", "Started"),
            ("draft", "awaiting_admin", "Draft"),
            ("completed", "completed", "Completed"),
            ("canceled", "cancelled", "Canceled"),
            ("postponed", "completed", "postponed"),
        ],
    )
    def it_reads_each_status_eventbrite_sends(client: Client, status: str, badge: str, label: str):
        from django.utils import timezone

        offering = _listed(eventbrite_status=status, eventbrite_checked_at=timezone.now())
        client.force_login(_admin())

        html = _tab(client, offering)

        assert f'pl-lifecycle-badge--{badge}" data-eventbrite-status="{status}">{label}</span>' in html

    def it_has_no_listing_address_without_an_event():
        assert _live().eventbrite_listing_url == ""
