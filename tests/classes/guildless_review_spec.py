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
from classes.models import ClassApproval, ClassMessage, ClassOffering, GuildlessReview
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

    def category_of(self, guild: Guild):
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


def describe_AC3_the_copy():
    def it_tells_the_reviewer_in_the_email_with_the_live_percent(space: _Space):
        body = _digest(space.lead_b)
        assert "no guild yet" in body
        assert "adds it to your guild" in body
        assert "receives 10% of its sales" in body

    def it_reads_a_changed_percent():
        BillingSettings.objects.update_or_create(pk=1, defaults={"class_guild_percent": Decimal("12.50")})
        lead = _person("lead-pct")
        GuildFactory(name="Delta Guild", guild_lead=lead)
        offering = ClassOfferingFactory(
            ready=True, status=ClassOffering.Status.DRAFT, category=CategoryFactory(name="Open Studio", slug="os")
        )
        offering.submit_for_review()
        assert "receives 12.5% of its sales" in _digest(lead)

    def it_tells_the_reviewer_on_the_review_page(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert "data-guildless-copy" in html
        assert "data-no-guild-yet" in html
        assert "Approving adds it to your guild" in html
        assert "10% of the class" in html


def describe_AC4_approving_takes_the_class_in():
    def it_refiles_publishes_and_tells_the_instructor_the_guild(client: Client, space: _Space):
        client.force_login(space.reviewer_b.user)
        response = client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        assert response.status_code == 302
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PUBLISHED
        assert space.offering.category == space.category_of(space.guild_b)
        decided = space.offering.approvals.get(role=ClassApproval.Role.GUILD_LEAD)
        assert decided.decision == APPROVED
        assert decided.decided_by == space.reviewer_b.user
        assert decided.opened_for_guild == space.guild_b
        space.gate.refresh_from_db()
        assert space.gate.closed_by_another_approval is True
        live = [m for m in mail.outbox if m.to == [space.instructor.user.email] and "is live" in m.subject]
        assert len(live) == 1
        assert "part of the Beta Guild" in live[0].body

    def it_does_not_ask_the_guilds_lead_about_the_gate_it_opened(client: Client, space: _Space):
        client.force_login(space.reviewer_b.user)
        client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        gate = space.offering.approvals.get(role=ClassApproval.Role.GUILD_LEAD)
        assert not Notification.objects.filter(url=_review_url(gate)).exists()

    def it_refuses_an_unready_class_and_leaves_it_guildless(client: Client, space: _Space):
        ClassOffering.objects.filter(pk=space.offering.pk).update(capacity=0)
        client.force_login(space.lead_b.user)
        response = client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        assert response.status_code == 200
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PENDING
        assert space.offering.category == space.general

    def describe_take_into_guild():
        def it_refuses_a_class_already_in_a_guild(space: _Space):
            offering = ClassOfferingFactory(category=space.category_of(space.guild_a))
            with pytest.raises(ValidationError, match="already in a guild"):
                offering.take_into_guild(space.guild_a, user=space.lead_a.user)

        def it_refuses_a_guild_with_no_class_category(space: _Space):
            space.category_of(space.guild_b).delete()
            with pytest.raises(ValidationError, match="no class category"):
                space.offering.take_into_guild(space.guild_b, user=space.lead_b.user)
            space.offering.refresh_from_db()
            assert space.offering.category == space.general

        def it_refuses_a_guild_the_reviewer_does_not_review(space: _Space):
            with pytest.raises(ValidationError, match="Alpha Guild"):
                space.offering.take_into_guild(space.guild_a, user=space.lead_b.user)

        def it_refuses_a_login_with_no_member():
            user = UserFactory(username="bare@example.com")
            Member.objects.filter(user=user).delete()
            offering = ClassOfferingFactory(category=CategoryFactory(name="Workshop", slug="workshop"))
            with pytest.raises(ValidationError):
                offering.take_into_guild(GuildFactory(name="Epsilon Guild"), user=user)


def describe_AC5_a_reviewer_of_several_guilds():
    @pytest.fixture
    def both(space: _Space) -> Member:
        GuildStaffMembershipFactory(
            guild=space.guild_b, member=space.lead_a, role=Role.SECRETARY, can_review_classes=True
        )
        return space.lead_a

    def it_offers_each_of_their_guilds(client: Client, space: _Space, both: Member):
        client.force_login(both.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert "data-guild-picker" in html
        assert "Alpha Guild" in html and "Beta Guild" in html
        assert "Keep it General" not in html

    def it_asks_which_guild_before_approving(client: Client, space: _Space, both: Member):
        client.force_login(both.user)
        response = client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        assert "Pick which guild takes this class." in response.content.decode()
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PENDING

    def it_files_it_under_the_guild_they_picked(client: Client, space: _Space, both: Member):
        client.force_login(both.user)
        client.post(_review_url(space.gate), {"decision": APPROVED, "notes": "", "guild": str(space.guild_b.pk)})
        space.offering.refresh_from_db()
        assert space.offering.category == space.category_of(space.guild_b)

    def it_shows_no_picker_to_a_reviewer_of_one_guild(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        assert "data-guild-picker" not in client.get(_review_url(space.gate)).content.decode()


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


def describe_who_may_decide_it():
    def it_offers_the_signed_out_link_only_changes(client: Client, space: _Space):
        html = client.get(_review_url(space.gate)).content.decode()
        assert 'value="changes_requested"' in html
        assert 'value="approved"' not in html
        assert 'value="denied"' not in html
        assert reverse("account_login") in html

    def it_refuses_an_approval_or_decline_posted_signed_out(client: Client, space: _Space):
        for decision in (APPROVED, DENIED):
            client.post(_review_url(space.gate), {"decision": decision, "notes": "Fine."})
        space.gate.refresh_from_db()
        assert space.gate.decision == ""

    def it_never_offers_a_guild_reviewer_decline(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        client.post(_review_url(space.gate), {"decision": DENIED, "notes": "No."})
        space.gate.refresh_from_db()
        assert space.gate.decision == ""

    def it_shows_someone_who_reviews_no_guild_a_plain_reason(client: Client, space: _Space):
        client.force_login(space.plain.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert "Only guild leads, Class Reviewers and admins can review it." in html
        assert 'name="decision"' not in html

    def it_lets_a_class_approver_decline(client: Client, space: _Space):
        client.force_login(space.approver.user)
        client.post(_review_url(space.gate), {"decision": DENIED, "notes": "Not a fit."})
        space.gate.refresh_from_db()
        assert space.gate.decision == DENIED

    def describe_guildless_review_for():
        def it_is_none_for_a_guilded_class_gate(space: _Space):
            offering = ClassOfferingFactory(ready=True, status="draft", category=space.category_of(space.guild_a))
            offering.submit_for_review()
            assert offering.approvals.get().guildless_review_for(space.lead_a.user) is None

        def it_gives_a_superuser_every_decision_and_general(space: _Space):
            root = UserFactory(username="root1804@example.com", is_superuser=True, is_staff=True)
            review = space.gate.guildless_review_for(root)
            assert review == GuildlessReview(decisions=[APPROVED, CHANGES, DENIED], guilds=[], may_keep_general=True)

        def it_gives_a_login_with_no_member_nothing(space: _Space):
            user = UserFactory(username="nomember@example.com")
            Member.objects.filter(user=user).delete()
            assert space.gate.guildless_review_for(user).decisions == []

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

        def it_refuses_a_guild_reviewer_approving_without_a_guild(space: _Space):
            with pytest.raises(ValidationError, match="Pick which guild"):
                space.offering.record_review_decision(
                    APPROVED, role="admin", approval=space.gate, user=space.lead_a.user, notes=""
                )


def describe_AC7_one_guild_takes_it():
    def it_leaves_every_other_queue(client: Client, space: _Space):
        client.force_login(space.lead_b.user)
        client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        assert list(ClassOffering.objects.awaiting_guild_lead(space.lead_a)) == []
        assert list(ClassOffering.objects.awaiting_guild_lead(space.reviewer_b)) == []

    def it_records_nothing_for_a_late_approval_and_says_so(client: Client, space: _Space):
        late = Client()
        late.force_login(space.lead_a.user)
        client.force_login(space.lead_b.user)
        client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        response = late.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        assert "Another reviewer already decided this class." in response.content.decode()
        space.offering.refresh_from_db()
        assert space.offering.category == space.category_of(space.guild_b)
        assert space.offering.approvals.filter(decided_by=space.lead_a.user).count() == 0

    def it_returns_nothing_when_a_stale_copy_loses_the_race(space: _Space):
        stale = ClassOffering.objects.get(pk=space.offering.pk)
        assert space.offering.take_into_guild(space.guild_b, user=space.lead_b.user) is not None
        assert stale.take_into_guild(space.guild_a, user=space.lead_a.user) is None
        space.offering.refresh_from_db()
        assert space.offering.category == space.category_of(space.guild_b)


def describe_AC8_an_admin_approving():
    def it_publishes_the_class_guildless_with_no_picker(client: Client, space: _Space):
        client.force_login(space.approver.user)
        html = client.get(_review_url(space.gate)).content.decode()
        assert "data-guild-picker" not in html
        assert "Approving publishes it without a guild." in html
        client.post(_review_url(space.gate), {"decision": APPROVED, "notes": ""})
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PUBLISHED
        assert space.offering.category == space.general

    def describe_an_admin_who_also_leads_a_guild():
        @pytest.fixture
        def admin_lead(space: _Space) -> Member:
            admin = _person("admin-lead")
            Member.objects.filter(pk=admin.pk).update(fog_role=Member.FogRole.ADMIN)
            GuildStaffMembershipFactory(guild=space.guild_a, member=admin, role=Role.SECRETARY, can_review_classes=True)
            return admin

        def it_offers_their_guild_or_keep_it_general(client: Client, space: _Space, admin_lead: Member):
            client.force_login(admin_lead.user)
            html = client.get(_review_url(space.gate)).content.decode()
            assert "data-guild-picker" in html
            assert "Keep it General" in html
            assert "unless you keep it General" in html

        def it_keeps_it_general_when_asked(client: Client, space: _Space, admin_lead: Member):
            client.force_login(admin_lead.user)
            client.post(_review_url(space.gate), {"decision": APPROVED, "notes": "", "guild": "general"})
            space.offering.refresh_from_db()
            assert space.offering.status == ClassOffering.Status.PUBLISHED
            assert space.offering.category == space.general

        def it_takes_it_in_when_they_pick_their_guild(client: Client, space: _Space, admin_lead: Member):
            client.force_login(admin_lead.user)
            client.post(_review_url(space.gate), {"decision": APPROVED, "notes": "", "guild": str(space.guild_a.pk)})
            space.offering.refresh_from_db()
            assert space.offering.category == space.category_of(space.guild_a)

    def it_approves_from_the_admin_review_page_too(client: Client, space: _Space):
        client.force_login(space.approver.user)
        client.post(
            reverse("classes:admin_class_review", kwargs={"pk": space.offering.pk}),
            {"decision": APPROVED, "notes": ""},
        )
        space.offering.refresh_from_db()
        assert space.offering.status == ClassOffering.Status.PUBLISHED
        assert space.offering.category == space.general


def describe_what_stays_as_it_was():
    def it_still_asks_the_lead_when_an_admin_refiles_a_pending_class_into_a_guild(space: _Space):
        space.offering.category = space.category_of(space.guild_b)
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
    def it_is_unchanged_without_a_guildless_review():
        form = ClassReviewDecisionForm({"decision": APPROVED, "notes": ""})
        assert form.is_valid()
        assert form.cleaned_data["guild"] == ""
        assert "guild" not in form.fields

    def it_fills_in_a_lone_guild(space: _Space):
        review = GuildlessReview(decisions=[APPROVED, CHANGES], guilds=[space.guild_b], may_keep_general=False)
        form = ClassReviewDecisionForm({"decision": APPROVED, "notes": ""}, guildless=review)
        assert form.is_valid()
        assert form.cleaned_data["guild"] == str(space.guild_b.pk)

    def it_leaves_the_guild_blank_when_asking_for_changes(space: _Space):
        review = GuildlessReview(decisions=[APPROVED, CHANGES], guilds=[space.guild_b], may_keep_general=False)
        form = ClassReviewDecisionForm({"decision": CHANGES, "notes": "More photos."}, guildless=review)
        assert form.is_valid()
        assert form.cleaned_data["guild"] == ""
