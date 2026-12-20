"""BDD specs for the tokenized (unauthenticated) class review view."""

from __future__ import annotations

import re

import pytest
from django.test import override_settings
from django.urls import reverse

from classes.factories import ClassOfferingFactory
from classes.models import ClassApproval, ClassOffering


def describe_class_review():
    def it_returns_200_with_valid_token(client, db):
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        response = client.get(reverse("classes:class_review", kwargs={"token": row.token}))
        assert response.status_code == 200

    def it_wraps_the_notes_field_in_a_themed_wrapper(client, db):
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        response = client.get(reverse("classes:class_review", kwargs={"token": row.token}))
        # The notes control is rendered through components/form_field.html, so it sits in the
        # theme-correct .pl-form-group wrapper instead of falling through to a bare white textarea.
        assert b"pl-form-group" in response.content
        assert b'name="notes"' in response.content

    def it_renders_the_not_awaiting_state_for_an_unknown_token_without_class_details(client, db):
        offering = ClassOfferingFactory(title="Secret Draft", status=ClassOffering.Status.DRAFT)
        response = client.get(reverse("classes:class_review", kwargs={"token": "not-a-real-token"}))
        assert response.status_code == 200
        assert b"not awaiting review" in response.content
        assert b"Secret Draft" not in response.content
        assert b'name="decision"' not in response.content
        assert offering.approvals.count() == 0

    def it_does_not_require_login(client, db):
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        # Unauthenticated client should reach the page
        response = client.get(reverse("classes:class_review", kwargs={"token": row.token}))
        assert response.status_code == 200

    def it_records_approved_decision_on_post(admin_user, client, db):
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        # A class with no guild takes Approve and Decline only from someone signed in (#1804).
        client.force_login(admin_user)
        response = client.post(
            reverse("classes:class_review", kwargs={"token": row.token}),
            {"decision": ClassApproval.Decision.APPROVED, "notes": ""},
        )
        assert response.status_code == 302
        row.refresh_from_db()
        assert row.decision == ClassApproval.Decision.APPROVED
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED

    def it_records_denial_on_post(admin_user, client, db):
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        # A class with no guild takes Approve and Decline only from someone signed in (#1804).
        client.force_login(admin_user)
        response = client.post(
            reverse("classes:class_review", kwargs={"token": row.token}),
            {"decision": ClassApproval.Decision.DENIED, "notes": "Not suitable."},
        )
        assert response.status_code == 302
        row.refresh_from_db()
        assert row.decision == ClassApproval.Decision.DENIED
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.DRAFT

    def it_shows_the_notes_error_once_when_declining_without_notes(admin_user, client, db):
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        # A class with no guild takes Approve and Decline only from someone signed in (#1804).
        client.force_login(admin_user)
        response = client.post(
            reverse("classes:class_review", kwargs={"token": row.token}),
            {"decision": ClassApproval.Decision.DENIED, "notes": ""},
        )
        assert response.status_code == 200
        # form_field.html renders the notes error inline; the top-of-form loop is scoped to
        # `decision` only, so the notes error must appear exactly once (not duplicated, not orphaned).
        assert response.content.decode().count("Please leave a note so the instructor knows what to change.") == 1
        row.refresh_from_db()
        assert row.decision == ""

    def it_ignores_post_when_decision_already_recorded(admin_user, client, db):
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        # A class with no guild takes Approve and Decline only from someone signed in (#1804).
        client.force_login(admin_user)
        # Record first decision
        client.post(
            reverse("classes:class_review", kwargs={"token": row.token}),
            {"decision": ClassApproval.Decision.APPROVED, "notes": ""},
        )
        # Second POST: decision guard blocks it; view re-renders (200) rather than redirecting
        response = client.post(
            reverse("classes:class_review", kwargs={"token": row.token}),
            {"decision": ClassApproval.Decision.DENIED, "notes": "Changed my mind"},
        )
        assert response.status_code == 200
        row.refresh_from_db()
        assert row.decision == ClassApproval.Decision.APPROVED


def describe_class_review_preview():
    def it_renders_the_student_preview_for_a_valid_token(client, db):
        offering = ClassOfferingFactory(ready=True, slug="prev-ok", status=ClassOffering.Status.PENDING)
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.GUILD_LEAD)
        response = client.get(reverse("classes:class_review_preview", kwargs={"token": row.token}))
        assert response.status_code == 200
        assert b"Preview" in response.content  # the public detail preview banner
        assert offering.title.encode() in response.content

    def it_does_not_require_login(client, db):
        offering = ClassOfferingFactory(ready=True, slug="prev-anon", status=ClassOffering.Status.DRAFT)
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        # Anonymous client (no force_login) still reaches the preview.
        response = client.get(reverse("classes:class_review_preview", kwargs={"token": row.token}))
        assert response.status_code == 200

    def it_returns_404_with_invalid_token(client, db):
        response = client.get(reverse("classes:class_review_preview", kwargs={"token": "not-a-real-token"}))
        assert response.status_code == 404

    def it_shows_the_cropped_copy_on_the_banner(client, db):
        # Issue #547: a reviewer sees the banner members will, the copy cut to the crop box.
        offering = ClassOfferingFactory(
            ready=True,
            slug="prev-cropped",
            status=ClassOffering.Status.PENDING,
            image__width=1000,
            image__height=600,
            hero_crop_x=100,
            hero_crop_y=50,
            hero_crop_w=400,
            hero_crop_h=225,
        )
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        body = client.get(reverse("classes:class_review_preview", kwargs={"token": row.token})).content.decode()
        banner = re.search(r'<img class="cp-detail__hero-img"[^>]*>', body)
        assert banner is not None, "no banner rendered"
        assert f'src="{offering.hero_cropped.url}"' in banner.group(0)
        assert "hero-crops/" in offering.hero_cropped.url

    def it_is_framable_same_origin(client, db):
        offering = ClassOfferingFactory(ready=True, slug="prev-frame", status=ClassOffering.Status.PENDING)
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        response = client.get(reverse("classes:class_review_preview", kwargs={"token": row.token}))
        assert response.headers["X-Frame-Options"] == "SAMEORIGIN"


def describe_the_review_page_layout():
    """Pipeline and details lead, the decision follows, the preview closes the page."""

    def _review_html(client, db) -> str:
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT, title="Kiln Basics")
        (row,) = offering.submit_for_review()
        return client.get(reverse("classes:class_review", kwargs={"token": row.token})).content.decode()

    def it_puts_the_pipeline_and_details_above_the_decision_and_the_preview_last(client, db):
        html = _review_html(client, db)
        pipeline = html.index("Review Pipeline")
        details = html.index("Class Details")
        assert html.count(">Submit</button>") == 1
        decision = html.index(">Submit</button>")
        preview = html.index("Student Preview")
        assert pipeline < details < decision < preview

    def it_frames_the_preview_chromeless_but_links_the_real_page_for_a_new_tab(client, db):
        offering = ClassOfferingFactory(ready=True, slug="layout-frame", status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        html = client.get(reverse("classes:class_review", kwargs={"token": row.token})).content.decode()
        preview_url = reverse("classes:class_review_preview", kwargs={"token": row.token})
        # The iframe strips the chrome; the "Open in a new tab" link deliberately does not,
        # so that opens the page a student actually lands on.
        assert f'src="{preview_url}?framed=1"' in html
        assert f'href="{preview_url}" target="_blank"' in html

    def it_lays_readiness_out_as_a_grid_with_a_count(client, db):
        # A class can only be submitted once it is ready, so build the pending review row
        # directly to reach the readiness card while the class is still awaiting a decision.
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.PENDING, title="Grid Readiness")
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        html = client.get(reverse("classes:class_review", kwargs={"token": row.token})).content.decode()
        assert "pl-readiness--grid" in html
        assert "pl-readiness-count" in html
        assert "5 of 5 ready" in html


def describe_the_framed_preview():
    """``?framed=1`` strips every chrome layer; without it the page is unchanged."""

    def _preview(client, offering, *, framed: bool):
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        url = reverse("classes:class_review_preview", kwargs={"token": row.token})
        return client.get(f"{url}?framed=1" if framed else url)

    def it_drops_the_sidebar_and_every_topbar_when_framed(client, db):
        offering = ClassOfferingFactory(ready=True, slug="framed-on", status=ClassOffering.Status.PENDING)
        html = _preview(client, offering, framed=True).content.decode()
        assert "hub-sidebar" not in html
        assert "pl-topbar" not in html
        assert "pl-public-topbar" not in html
        assert "cp-topbar" not in html
        assert offering.title in html  # the class page itself is still all there

    def it_drops_the_hub_chrome_for_a_logged_in_reviewer(client, db, admin_user):
        """The authenticated path is the one the review page actually embeds.

        The token preview is anonymous, so its "no hub-sidebar, no pl-topbar" assertions hold
        with or without the flag and prove nothing about the gate. admin_class_review frames
        classes:class_preview, which is @login_required, so the sidebar and topbar WOULD
        render here — this is the case the suppression exists for.
        """
        offering = ClassOfferingFactory(ready=True, slug="framed-auth", status=ClassOffering.Status.PENDING)
        client.force_login(admin_user)
        url = reverse("classes:class_preview", kwargs={"pk": offering.pk})

        plain = client.get(url).content.decode()
        assert "hub-sidebar" in plain
        assert "pl-topbar" in plain

        framed = client.get(f"{url}?framed=1").content.decode()
        assert "hub-sidebar" not in framed
        assert "pl-topbar" not in framed
        # The wrapper must lose its sidebar offset too, or the preview renders with a dead
        # 220px gutter inside the iframe: no sidebar, but still the margin left for one.
        assert "hub-main-wrapper--expanded" in framed
        assert offering.title in framed

    def it_keeps_the_chrome_without_the_flag(client, db):
        offering = ClassOfferingFactory(ready=True, slug="framed-off", status=ClassOffering.Status.PENDING)
        html = _preview(client, offering, framed=False).content.decode()
        assert "topbar" in html
        assert offering.title in html

    def it_ignores_the_flag_on_any_other_page(client, db, admin_user):
        # Only the preview honors it: no other surface can be stripped by a query param.
        client.force_login(admin_user)
        html = client.get(f"{reverse('hub_home')}?framed=1").content.decode()
        assert "hub-sidebar" in html
        assert '<base target="_top">' not in html
        assert 'hx-boost="true"' in html

    def it_opens_every_link_in_the_whole_window_when_framed(client, db, admin_user):
        """#1217: a boosted click swapped the whole portal into the frame, and its URL then refused to reload there."""
        offering = ClassOfferingFactory(ready=True, slug="framed-links", status=ClassOffering.Status.PENDING)
        client.force_login(admin_user)
        url = reverse("classes:class_preview", kwargs={"pk": offering.pk})

        framed = client.get(f"{url}?framed=1").content.decode()
        assert '<base target="_top">' in framed
        assert 'hx-boost="false"' in framed
        assert 'hx-boost="true"' not in framed

    def it_keeps_boosted_links_in_the_unframed_preview(client, db, admin_user):
        offering = ClassOfferingFactory(ready=True, slug="framed-links-off", status=ClassOffering.Status.PENDING)
        client.force_login(admin_user)
        plain = client.get(reverse("classes:class_preview", kwargs={"pk": offering.pk})).content.decode()
        assert '<base target="_top">' not in plain
        assert 'hx-boost="true"' in plain


def describe_the_review_header():
    """The emailed review page carries a brand-only header, with no navigation in it at all.

    A tokenized reviewer has no account and exactly one job, so the shared public navbar's
    exits (Classes, My account, Sign up, Log in, the member cluster) are all removed here.
    ``classes.emails`` builds the review link against the book host, so every case below runs
    on the guest surface, which is where that header would otherwise be richest.
    """

    @pytest.fixture
    def member_persona_user(db):
        """An ACTIVE member that also carries an ``airtable_record_id``.

        Copied from ``classes/spec/views/public_spec.py``. That combination is what
        ``core.context_processors.persona`` reads as ``"member"``, and only that persona
        renders the topbar's ``__ext`` / ``__pill`` cluster — asserting those absent under
        any other user would pass on unmodified main and prove nothing.
        """
        from django.contrib.auth import get_user_model

        from membership.models import Member, MembershipPlan

        plan, _ = MembershipPlan.objects.get_or_create(name="Standard", defaults={"monthly_price": "50.00"})
        user, _ = get_user_model().objects.get_or_create(
            username="fog@example.com", defaults={"email": "fog@example.com"}
        )
        Member.objects.update_or_create(
            user=user,
            defaults={
                "full_legal_name": "Fog Member",
                "fog_role": Member.FogRole.MEMBER,
                "membership_plan": plan,
                "status": Member.Status.ACTIVE,
                "airtable_record_id": "recFOG123",
            },
        )
        return user

    def _valid_token_url() -> str:
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT)
        (row,) = offering.submit_for_review()
        return reverse("classes:class_review", kwargs={"token": row.token})

    def _unknown_token_url() -> str:
        return reverse("classes:class_review", kwargs={"token": "not-a-real-token"})

    def _header_markup(html: str) -> str:
        """The minimal header's own markup only.

        Scoped deliberately: the review page body is full of links and buttons, so a
        "no focusable element" assertion against the whole document could never fail.
        """
        start = html.index('<header class="pl-public-topbar pl-public-topbar--minimal"')
        return html[start : html.index("</header>", start)]

    def _assert_brand_only_header(response) -> str:
        """Assert the header is present, is the brand, and holds nothing to click."""
        from core.models import SiteConfiguration

        assert response.status_code == 200
        html = response.content.decode()
        assert "pl-public-topbar--minimal" in html
        header = _header_markup(html)
        assert SiteConfiguration.load().org_short_name in header
        assert "Member Portal" in header
        assert "<a" not in header
        assert "<button" not in header
        return html

    def describe_for_an_anonymous_reviewer():
        def it_renders_the_brand_alone_with_no_sign_in_exits(client, db):
            url = _valid_token_url()
            with override_settings(PUBLIC_HOSTS=["testserver"]):
                response = client.get(url)
            html = _assert_brand_only_header(response)
            assert "pl-public-topbar__signup" not in html
            assert "pl-public-topbar__login" not in html

        def it_renders_the_brand_alone_on_a_dead_review_link(client, db):
            with override_settings(PUBLIC_HOSTS=["testserver"]):
                response = client.get(_unknown_token_url())
            html = _assert_brand_only_header(response)
            assert "pl-public-topbar__signup" not in html
            assert "pl-public-topbar__login" not in html

    def describe_for_a_reviewer_who_happens_to_be_logged_in():
        def it_renders_the_brand_alone_with_no_member_chrome(client, db, member_persona_user):
            client.force_login(member_persona_user)
            url = _valid_token_url()
            with override_settings(PUBLIC_HOSTS=["testserver"]):
                response = client.get(url)
            html = _assert_brand_only_header(response)
            for marker in (
                "pl-public-topbar__logout",
                "pl-public-topbar__ext",
                "pl-public-topbar__pill",
                "pl-public-topbar__link",
                "pl-public-topbar__nav",
            ):
                assert marker not in html

        def it_renders_the_brand_alone_on_a_dead_review_link(client, db, member_persona_user):
            client.force_login(member_persona_user)
            with override_settings(PUBLIC_HOSTS=["testserver"]):
                response = client.get(_unknown_token_url())
            html = _assert_brand_only_header(response)
            for marker in (
                "pl-public-topbar__logout",
                "pl-public-topbar__ext",
                "pl-public-topbar__pill",
                "pl-public-topbar__link",
                "pl-public-topbar__nav",
            ):
                assert marker not in html
