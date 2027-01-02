"""BDD specs for reviewing a class with no guild (#1804).

A class filed under a category with no guild opens one Admin gate. Every guild lead and Class
Reviewer is asked too: any of them may approve it into their guild, which refiles it under the
guild's category and publishes it, or ask for changes and leave it guildless. Admins and Class
Approvers keep their path; one who also reviews a guild picks a guild or keeps it General.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from billing.models import BillingSettings
from classes.factories import CategoryFactory, ClassOfferingFactory, InstructorFactory, UserFactory
from classes.forms import ClassReviewDecisionForm
from classes.models import Category, ClassApproval, ClassMessage, ClassOffering, GuildMoveOptions
from core.models import Notification
from membership.models import AdminCapability, Guild, GuildStaffMembership, Member
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory

pytestmark = pytest.mark.django_db

Role = GuildStaffMembership.Role
APPROVED = ClassApproval.Decision.APPROVED
CHANGES = ClassApproval.Decision.CHANGES_REQUESTED
DENIED = ClassApproval.Decision.DENIED


@pytest.fixture(autouse=True)
def _outbox() -> None:
    mail.outbox = []


def _person(slug: str) -> Member:
    """A member with a login and an email."""
    user = UserFactory(username=f"{slug}@example.com", email=f"{slug}@example.com", first_name=slug, last_name="Test")
    return Member.objects.get(user=user)


def _teacher(slug: str) -> Member:
    """A member with a login who can teach, so the teaching overview opens for them."""
    user = UserFactory(username=f"{slug}@example.com", email=f"{slug}@example.com", first_name=slug, last_name="Test")
    return InstructorFactory(user=user, instructor_slug=slug)


class _Space:
    """Two guilds with leads, a Class Reviewer, plain staff, a Class Approver and a guildless class."""

    def __init__(self) -> None:
        self.lead_a = _teacher("lead-a")
        self.guild_a = GuildFactory(name="Alpha Guild", guild_lead=self.lead_a)
        self.lead_b = _person("lead-b")
        self.guild_b = GuildFactory(name="Beta Guild", guild_lead=self.lead_b)
        self.reviewer_b = _person("reviewer-b")
        GuildStaffMembershipFactory(
            guild=self.guild_b, member=self.reviewer_b, role=Role.SECRETARY, can_review_classes=True
        )
        self.plain = _person("plain-a")
        GuildStaffMembershipFactory(guild=self.guild_a, member=self.plain, role=Role.TREASURER)
        self.approver = _person("approver")
        self.approver.admin_capabilities.create(capability=AdminCapability.Capability.CLASS_APPROVER)
        self.instructor = _teacher("instructor")
        self.general = CategoryFactory(name="General", slug="general")
        self.offering = ClassOfferingFactory(
            ready=True, title="Intro to Things", status=ClassOffering.Status.DRAFT, category=self.general
        )
        self.offering.set_instructors([self.instructor])
        self.offering.submit_for_review()
        self.gate = self.offering.approvals.get(role=ClassApproval.Role.ADMIN)

    def category_of(self, guild: Guild) -> Category:
        return guild.categories.get()


@pytest.fixture
def space() -> _Space:
    return _Space()


def _review_url(gate: ClassApproval) -> str:
    return reverse("classes:class_review", kwargs={"token": gate.token})


def _bells(member: Member) -> int:
    return Notification.objects.filter(trigger="class_review_requested", user=member.user).count()


def _digest(member: Member) -> str:
    from tests.core.events.digest_support import digest_emails

    return "".join(message.body for message in digest_emails(member.user.email))


def describe_is_guildless():
    def it_is_true_for_a_category_with_no_guild(space: _Space):
        assert space.offering.is_guildless is True

    def it_is_false_for_a_guild_category(space: _Space):
        offering = ClassOfferingFactory(category=space.category_of(space.guild_a))
        assert offering.is_guildless is False


def describe_AC1_the_review_queues():
    def describe_awaiting_guild_lead():
        def it_lists_the_class_for_every_guild_lead_and_class_reviewer(space: _Space):
            for member in (space.lead_a, space.lead_b, space.reviewer_b):
                assert list(ClassOffering.objects.awaiting_guild_lead(member)) == [space.offering]

        def it_leaves_out_plain_staff_and_everyone_else(space: _Space):
            assert list(ClassOffering.objects.awaiting_guild_lead(space.plain)) == []
            assert list(ClassOffering.objects.awaiting_guild_lead(space.approver)) == []

        def it_leaves_out_a_lead_of_a_guild_with_no_category(space: _Space):
            loner = _person("loner")
            lonely = GuildFactory(name="Lonely Guild", guild_lead=loner)
            lonely.categories.all().delete()
            assert list(ClassOffering.objects.awaiting_guild_lead(loner)) == []

        def it_drops_the_class_once_a_reviewer_asked_for_changes(space: _Space):
            space.gate.decide(CHANGES, notes="Add a photo.")
            assert list(ClassOffering.objects.awaiting_guild_lead(space.lead_a)) == []

    def describe_the_teaching_overview():
        def it_marks_the_class_no_guild_yet_and_links_its_review(client: Client, space: _Space):
            client.force_login(space.lead_a.user)
            html = client.get(reverse("classes:teach_overview")).content.decode()
            assert "data-no-guild-yet" in html
            assert _review_url(space.gate) in html
            assert reverse("classes:teach_class_edit", kwargs={"pk": space.offering.pk}) not in html

    def describe_the_guild_page_needs_attention():
        def _page(client: Client, member: Member, guild: Guild) -> str:
            client.force_login(member.user)
            response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
            assert response.status_code == 200
            return response.content.decode()

        def it_lists_the_class_for_the_lead_marked_no_guild_yet(client: Client, space: _Space):
            html = _page(client, space.lead_a, space.guild_a)
            assert _review_url(space.gate) in html
            assert "data-no-guild-yet" in html

        def it_lists_it_beside_the_guilds_own_class_whose_links_stay(client: Client, space: _Space):
            own = ClassOfferingFactory(
                ready=True, status=ClassOffering.Status.DRAFT, category=space.category_of(space.guild_a)
            )
            own.submit_for_review()
            html = _page(client, space.lead_a, space.guild_a)
            assert _review_url(own.approvals.get()) in html
            assert _review_url(space.gate) in html
            assert reverse("classes:teach_class_edit", kwargs={"pk": own.pk}) in html
            assert reverse("classes:teach_class_edit", kwargs={"pk": space.offering.pk}) not in html

        def it_does_not_list_it_for_plain_staff(client: Client, space: _Space):
            assert _review_url(space.gate) not in _page(client, space.plain, space.guild_a)


def describe_AC2_the_review_request():
    def it_reaches_every_guild_lead_class_reviewer_and_class_approver_once(space: _Space):
        for member in (space.lead_a, space.lead_b, space.reviewer_b, space.approver):
            assert _bells(member) == 1
        assert _bells(space.plain) == 0

    def it_reaches_a_class_approver_who_also_leads_a_guild_once_with_the_guildless_copy():
        approver_lead = _person("approver-lead")
        approver_lead.admin_capabilities.create(capability=AdminCapability.Capability.CLASS_APPROVER)
        GuildFactory(name="Gamma Guild", guild_lead=approver_lead)
        offering = ClassOfferingFactory(
            ready=True, status=ClassOffering.Status.DRAFT, category=CategoryFactory(name="Workshop", slug="workshop")
        )
        offering.submit_for_review()
        assert _bells(approver_lead) == 1
        assert "no guild yet" in _digest(approver_lead)

    def it_sends_the_admins_their_usual_request(space: _Space):
        body = _digest(space.approver)
        assert _review_url(space.gate) in body
        assert "no guild yet" not in body

    def it_asks_a_guilded_class_only_of_its_own_guild(space: _Space):
        offering = ClassOfferingFactory(
            ready=True, status=ClassOffering.Status.DRAFT, category=space.category_of(space.guild_a)
        )
        offering.submit_for_review()
        assert _bells(space.lead_a) == 2
        assert _bells(space.lead_b) == 1


def _move_url(offering: ClassOffering) -> str:
    return reverse("classes:class_review_move", kwargs={"pk": offering.pk})


def _move(client: Client, space: _Space, value: str, *, token: str | None = None):
    data = {"guild": value}
    if token is not None:
        data["token"] = token
    return client.post(_move_url(space.offering), data)


def describe_AC3_the_copy():
    def it_tells_the_reviewer_in_the_email_with_the_live_percent(space: _Space):
        body = _digest(space.lead_b)
        assert "no guild yet" in body
        assert "Move it into your guild from its review page" in body
        assert "earns 10% of its sales" in body

    def it_reads_a_changed_percent():
        BillingSettings.objects.update_or_create(pk=1, defaults={"class_guild_percent": Decimal("12.50")})
        lead = _person("lead-pct")
        GuildFactory(name="Delta Guild", guild_lead=lead)
        offering = ClassOfferingFactory(
            ready=True, status=ClassOffering.Status.DRAFT, category=CategoryFactory(name="Open Studio", slug="os")
        )
        offering.submit_for_review()
        assert "earns 12.5% of its sales" in _digest(lead)

    def it_marks_the_review_page_no_guild_yet(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert "data-no-guild-yet" in html


def describe_AC4_moving_it_into_a_guild():
    def it_shows_a_guild_reviewer_the_dropdown_with_their_guild(client: Client, space: _Space):
        client.force_login(space.reviewer_b.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert "data-guild-move" in html
        assert 'data-guidance-target="classes.take-into-guild"' in html
        assert "Beta Guild" in html
        assert "No guild" not in html.split("data-guild-move")[1].split("</form>")[0]

    def it_refiles_it_asks_the_lead_and_lands_on_the_new_review_page(
        client: Client, space: _Space, django_capture_on_commit_callbacks
    ):
        client.force_login(space.reviewer_b.user)
        with django_capture_on_commit_callbacks(execute=True):
            response = _move(client, space, str(space.guild_b.pk), token=space.gate.token)
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PENDING
        assert space.offering.category == space.category_of(space.guild_b)
        gate = space.offering.approvals.get(role=ClassApproval.Role.GUILD_LEAD)
        assert gate.opened_for_guild == space.guild_b
        assert response["Location"] == _review_url(gate)
        assert Notification.objects.filter(user=space.lead_b.user, url=_review_url(gate)).exists()
        page = client.get(response["Location"]).content.decode()
        assert "Moved to Beta Guild." in page

    def it_closes_the_admin_gate_every_guild_was_sent(client: Client, space: _Space):
        client.force_login(space.reviewer_b.user)
        _move(client, space, str(space.guild_b.pk))
        assert not ClassApproval.objects.filter(pk=space.gate.pk).exists()
        assert not Notification.objects.unread().filter(url=_review_url(space.gate)).exists()

    def it_lets_the_guild_approve_it_on_its_own_review_page(client: Client, space: _Space):
        client.force_login(space.reviewer_b.user)
        _move(client, space, str(space.guild_b.pk))
        gate = space.offering.approvals.get(role=ClassApproval.Role.GUILD_LEAD)
        client.post(_review_url(gate), {"decision": APPROVED, "notes": ""})
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PUBLISHED
        assert space.offering.category == space.category_of(space.guild_b)

    def it_offers_a_guild_reviewer_only_ask_for_changes(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert 'value="changes_requested"' in html
        assert 'value="approved"' not in html
        assert 'value="denied"' not in html

    def it_refuses_a_guild_reviewer_approving_it_where_it_is(space: _Space):
        with pytest.raises(ValidationError, match="Move this class into your guild first"):
            space.offering.record_review_decision(
                APPROVED, role="admin", approval=space.gate, user=space.lead_a.user, notes=""
            )


def describe_AC5_a_reviewer_of_several_guilds():
    @pytest.fixture
    def both(space: _Space) -> Member:
        GuildStaffMembershipFactory(
            guild=space.guild_b, member=space.lead_a, role=Role.SECRETARY, can_review_classes=True
        )
        return space.lead_a

    def it_offers_each_of_their_guilds(client: Client, space: _Space, both: Member):
        client.force_login(both.user)
        form = client.get(_review_url(space.gate)).content.decode().split("data-guild-move")[1].split("</form>")[0]
        assert "Alpha Guild" in form and "Beta Guild" in form

    def it_moves_it_into_the_guild_they_pick(client: Client, space: _Space, both: Member):
        client.force_login(both.user)
        _move(client, space, str(space.guild_b.pk))
        space.offering.refresh_from_db()
        assert space.offering.category == space.category_of(space.guild_b)

    def it_refuses_a_guild_outside_their_list(client: Client, space: _Space):
        other = GuildFactory(name="Zeta Guild", guild_lead=_person("lead-z"))
        client.force_login(space.lead_b.user)
        response = _move(client, space, str(other.pk), token=space.gate.token)
        assert response["Location"] == _review_url(space.gate)
        space.offering.refresh_from_db()
        assert space.offering.category == space.general
        assert "Pick a guild from the list." in client.get(response["Location"]).content.decode()


def describe_AC6_changes_and_messages_leave_it_guildless():
    def it_lets_a_guild_lead_ask_for_changes(client: Client, space: _Space):
        client.force_login(space.lead_a.user)
        client.post(_review_url(space.gate), {"decision": CHANGES, "notes": "Add the dates."})
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.DRAFT
        assert space.offering.category == space.general

    def it_lets_the_emailed_link_ask_for_changes_signed_out(client: Client, space: _Space):
        client.post(_review_url(space.gate), {"decision": CHANGES, "notes": "Add the dates."})
        space.gate.refresh_from_db()
        assert space.gate.decision == CHANGES

    def it_lets_a_guild_lead_send_a_message(client: Client, space: _Space):
        client.force_login(space.lead_a.user)
        url = reverse("classes:class_review_message", kwargs={"token": space.gate.token})
        client.post(url, {"body": "Which kiln will you use?"})
        assert ClassMessage.objects.filter(class_offering=space.offering, author=space.lead_a.user).exists()
        space.offering.refresh_from_db()
        assert space.offering.category == space.general

    def it_gives_plain_staff_no_side_on_the_messages(space: _Space):
        assert space.offering.message_side(space.plain.user) is None

    def it_gives_a_guild_lead_no_side_once_the_class_left_review(space: _Space):
        space.gate.decide(CHANGES, notes="Add the dates.")
        space.offering.refresh_from_db()
        assert space.offering.message_side(space.lead_a.user) is None


def describe_who_may_decide_or_move_it():
    def it_offers_the_signed_out_link_only_changes_and_no_dropdown(client: Client, space: _Space):
        html = client.get(_review_url(space.gate)).content.decode()
        assert 'value="changes_requested"' in html
        assert 'value="approved"' not in html
        assert 'value="denied"' not in html
        assert "data-guild-move" not in html

    def it_refuses_an_approval_or_decline_posted_signed_out(client: Client, space: _Space):
        for decision in (APPROVED, DENIED):
            client.post(_review_url(space.gate), {"decision": decision, "notes": "Fine."})
        space.gate.refresh_from_db()
        assert space.gate.decision == ""

    def it_sends_a_signed_out_move_to_sign_in(client: Client, space: _Space):
        response = _move(client, space, str(space.guild_b.pk))
        assert reverse("account_login") in response["Location"]

    def it_never_lets_a_guild_reviewer_decline(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        client.post(_review_url(space.gate), {"decision": DENIED, "notes": "No."})
        space.gate.refresh_from_db()
        assert space.gate.decision == ""

    def it_shows_someone_who_reviews_no_guild_a_plain_reason_and_no_dropdown(client: Client, space: _Space):
        client.force_login(space.plain.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert "Only guild leads, Class Reviewers and admins can review it." in html
        assert 'name="decision"' not in html
        assert "data-guild-move" not in html

    def it_404s_a_move_by_someone_who_may_not(client: Client, space: _Space):
        client.force_login(space.plain.user)
        assert _move(client, space, str(space.guild_a.pk)).status_code == 404

    def it_shows_a_guild_reviewer_no_dropdown_on_a_class_already_in_a_guild(client: Client, space: _Space):
        offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
        offering.submit_for_review()
        client.force_login(space.lead_a.user)
        html = client.get(_review_url(offering.approvals.get())).content.decode()
        assert "data-guild-move" not in html

    def it_lets_a_class_approver_decline(client: Client, space: _Space):
        client.force_login(space.approver.user)
        client.post(_review_url(space.gate), {"decision": DENIED, "notes": "Not a fit."})
        space.gate.refresh_from_db()
        assert space.gate.decision == DENIED

    def describe_guildless_decisions_for():
        def it_is_none_for_a_guilded_class_gate(space: _Space):
            offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
            offering.submit_for_review()
            assert offering.approvals.get().guildless_decisions_for(space.lead_a.user) is None

        def it_gives_a_superuser_every_decision(space: _Space):
            root = UserFactory(username="root1804@example.com", is_superuser=True, is_staff=True)
            assert space.gate.guildless_decisions_for(root) == [APPROVED, CHANGES, DENIED]

        def it_gives_a_login_with_no_member_nothing(space: _Space):
            user = UserFactory(username="nomember@example.com")
            Member.objects.filter(user=user).delete()
            assert space.gate.guildless_decisions_for(user) == []

    def describe_refuse_guildless_decision():
        def it_lets_any_decision_through_on_a_guilded_gate(space: _Space):
            offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
            offering.submit_for_review()
            offering.approvals.get().refuse_guildless_decision(DENIED, None)

        def it_asks_the_signed_out_link_to_sign_in(space: _Space):
            with pytest.raises(ValidationError, match="Sign in"):
                space.gate.refuse_guildless_decision(APPROVED, None)

        def it_refuses_someone_who_reviews_nothing(space: _Space):
            with pytest.raises(ValidationError, match="Only guild leads"):
                space.gate.refuse_guildless_decision(CHANGES, space.plain.user)

        def it_refuses_a_guild_reviewer_declining(space: _Space):
            with pytest.raises(ValidationError, match="decline"):
                space.gate.refuse_guildless_decision(DENIED, space.lead_a.user)


def describe_AC7_one_guild_takes_it():
    def it_leaves_every_other_queue(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        _move(client, space, str(space.guild_b.pk))
        assert list(ClassOffering.objects.awaiting_guild_lead(space.lead_a)) == []
        assert list(ClassOffering.objects.awaiting_guild_lead(space.reviewer_b)) == [space.offering]

    def it_refuses_a_second_guilds_late_move_and_says_so(client: Client, space: _Space):
        late = Client()
        late.force_login(space.lead_a.user)
        client.force_login(space.lead_b.user)
        _move(client, space, str(space.guild_b.pk))
        with pytest.raises(ValidationError, match="Another reviewer already moved this class into Beta Guild"):
            space.offering.move_to_guild(space.guild_a, user=space.lead_a.user)
        assert late.post(_move_url(space.offering), {"guild": str(space.guild_a.pk)}).status_code == 404
        space.offering.refresh_from_db()
        assert space.offering.category == space.category_of(space.guild_b)

    def it_records_nothing_on_the_old_link_once_moved(client: Client, space: _Space):
        late = Client()
        late.force_login(space.lead_a.user)
        client.force_login(space.lead_b.user)
        _move(client, space, str(space.guild_b.pk))
        response = late.post(_review_url(space.gate), {"decision": CHANGES, "notes": "Too late."})
        assert "not awaiting review" in response.content.decode()
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PENDING

    def it_tells_a_lead_whose_gate_an_admin_approval_closed(client: Client, space: _Space):
        offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
        offering.submit_for_review()
        gate = offering.approvals.get()
        offering.approve(space.approver.user)
        client.force_login(space.lead_a.user)
        assert "Another reviewer already decided this class." in client.get(_review_url(gate)).content.decode()


def describe_AC8_admins():
    def it_publishes_the_class_guildless_when_an_admin_approves(client: Client, space: _Space):
        client.force_login(space.approver.user)
        client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PUBLISHED
        assert space.offering.category == space.general

    def it_approves_from_the_admin_review_page_too(client: Client, space: _Space):
        client.force_login(space.approver.user)
        client.post(
            reverse("classes:admin_class_review", kwargs={"pk": space.offering.pk}),
            {"decision": APPROVED, "notes": ""},
        )
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PUBLISHED
        assert space.offering.category == space.general

    def it_shows_an_admin_every_guild_and_no_guild_with_the_current_one_selected(client: Client, space: _Space):
        client.force_login(space.approver.user)
        html = client.get(_review_url(space.gate)).content.decode()
        form = html.split("data-guild-move")[1].split("</form>")[0]
        assert "Alpha Guild" in form and "Beta Guild" in form
        assert 'value="none" selected' in form

    def it_moves_a_guildless_class_into_a_guild_and_returns_to_the_admin_page(client: Client, space: _Space):
        client.force_login(space.approver.user)
        response = _move(client, space, str(space.guild_a.pk), token=space.gate.token)
        assert response["Location"] == reverse("classes:admin_class_review", kwargs={"pk": space.offering.pk})
        space.offering.refresh_from_db()
        assert space.offering.category == space.category_of(space.guild_a)
        assert not ClassApproval.objects.filter(pk=space.gate.pk).exists()

    def it_moves_a_class_between_guilds(client: Client, space: _Space):
        offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
        offering.submit_for_review()
        client.force_login(space.approver.user)
        client.post(_move_url(offering), {"guild": str(space.guild_b.pk)})
        offering.refresh_from_db()
        assert offering.category == space.category_of(space.guild_b)
        assert offering.approvals.get(decision="").opened_for_guild == space.guild_b

    def it_moves_a_class_out_to_general_which_asks_every_guild(
        client: Client, space: _Space, django_capture_on_commit_callbacks
    ):
        offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
        offering.submit_for_review()
        client.force_login(space.approver.user)
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(_move_url(offering), {"guild": "none"})
        offering.refresh_from_db()
        assert offering.category == space.general
        gate = offering.approvals.get(decision="")
        assert gate.role == ClassApproval.Role.ADMIN
        assert Notification.objects.filter(user=space.lead_b.user, url=_review_url(gate)).exists()
        assert "Moved to No guild." in client.get(response["Location"]).content.decode()

    def it_keeps_a_guildless_class_where_it_is_on_no_guild(client: Client, space: _Space):
        client.force_login(space.approver.user)
        response = _move(client, space, "none", token=space.gate.token)
        assert response["Location"] == _review_url(space.gate)
        space.offering.refresh_from_db()
        assert space.offering.category == space.general

    def it_leaves_a_class_already_in_the_guild_alone(client: Client, space: _Space):
        offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
        offering.submit_for_review()
        gate = offering.approvals.get()
        client.force_login(space.approver.user)
        client.post(_move_url(offering), {"guild": str(space.guild_a.pk)})
        assert offering.approvals.get(decision="") == gate

    def it_says_why_when_there_is_no_general_class_type(client: Client, space: _Space):
        offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
        offering.submit_for_review()
        space.general.name = "Renamed"
        space.general.save(update_fields=["name"])
        client.force_login(space.approver.user)
        response = client.post(_move_url(offering), {"guild": "none"})
        assert "There is no General class type" in client.get(response["Location"]).content.decode()
        offering.refresh_from_db()
        assert offering.category == space.category_of(space.guild_a)


def describe_move_to_guild():
    def it_refuses_a_class_no_longer_pending(space: _Space):
        root = UserFactory(username="root-move@example.com", is_superuser=True, is_staff=True)
        stale = ClassOffering.objects.get(pk=space.offering.pk)
        space.gate.decide(CHANGES, notes="Add the dates.")
        with pytest.raises(ValidationError, match="no longer awaiting review"):
            stale.move_to_guild(space.guild_a, user=root)

    def it_refuses_someone_who_may_not_move_a_guildless_class(space: _Space):
        with pytest.raises(ValidationError, match="Only guild leads"):
            space.offering.move_to_guild(space.guild_a, user=space.plain.user)

    def it_refuses_a_guild_reviewer_taking_it_out_to_no_guild(space: _Space):
        with pytest.raises(ValidationError, match="Only admins and Class Approvers"):
            space.offering.move_to_guild(None, user=space.lead_a.user)

    def it_refuses_a_guild_the_reviewer_does_not_review(space: _Space):
        with pytest.raises(ValidationError, match="into Alpha Guild"):
            space.offering.move_to_guild(space.guild_a, user=space.lead_b.user)

    def describe_guild_move_options():
        def it_is_none_signed_out(space: _Space):
            assert space.offering.guild_move_options(None) is None

        def it_is_none_for_a_login_with_no_member(space: _Space):
            user = UserFactory(username="nomember-move@example.com")
            Member.objects.filter(user=user).delete()
            assert space.offering.guild_move_options(user) is None

        def it_gives_a_superuser_every_guild_and_no_guild(space: _Space):
            root = UserFactory(username="root-opts@example.com", is_superuser=True, is_staff=True)
            options = space.offering.guild_move_options(root)
            assert options == GuildMoveOptions(guilds=[space.guild_a, space.guild_b], allows_no_guild=True)


def describe_what_stays_as_it_was():
    def it_still_asks_the_lead_when_an_admin_refiles_a_pending_class_into_a_guild(
        space: _Space, django_capture_on_commit_callbacks
    ):
        space.offering.category = space.category_of(space.guild_b)
        with django_capture_on_commit_callbacks(execute=True):
            space.offering.save(update_fields=["category", "updated_at"])
        gate = space.offering.approvals.get(role=ClassApproval.Role.GUILD_LEAD)
        assert Notification.objects.filter(user=space.lead_b.user, url=_review_url(gate)).exists()

    def it_asks_only_the_admins_about_a_class_whose_guild_has_no_lead(space: _Space):
        leadless = GuildFactory(name="Leadless Guild")
        offering = ClassOfferingFactory(
            ready=True, status=ClassOffering.Status.DRAFT, category=leadless.categories.get()
        )
        offering.submit_for_review()
        gate = offering.approvals.get(role=ClassApproval.Role.ADMIN)
        assert Notification.objects.filter(user=space.approver.user, url=_review_url(gate)).exists()
        assert not Notification.objects.filter(user=space.lead_a.user, url=_review_url(gate)).exists()

    def it_lets_an_admin_approve_a_guilded_class_from_the_admin_page(client: Client, space: _Space):
        offering = ClassOfferingFactory(
            ready=True, status=ClassOffering.Status.DRAFT, category=space.category_of(space.guild_a)
        )
        offering.submit_for_review()
        client.force_login(space.approver.user)
        client.post(
            reverse("classes:admin_class_review", kwargs={"pk": offering.pk}), {"decision": APPROVED, "notes": ""}
        )
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED
        assert offering.category == space.category_of(space.guild_a)


def describe_the_decision_form():
    def it_is_unchanged_without_narrowed_decisions():
        form = ClassReviewDecisionForm({"decision": APPROVED, "notes": ""})
        assert form.is_valid()

    def it_refuses_a_decision_it_was_not_offered():
        form = ClassReviewDecisionForm({"decision": APPROVED, "notes": ""}, decisions=[CHANGES])
        assert not form.is_valid()
