"""BDD specs for the class preview's share link (#1433): the Access control, Reset Link and the shared page."""

from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from classes.factories import CategoryFactory, ClassOfferingFactory, InstructorFactory, UserFactory
from classes.models import ClassApproval, ClassOffering

NOINDEX = '<meta name="robots" content="noindex">'

# Smallest valid GIF, enough for a category hero ImageField to accept and store.
_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)


@pytest.fixture
def owner(db):
    user = UserFactory(username="share-owner@example.com")
    return InstructorFactory(user=user, full_legal_name="Share Owner", instructor_slug="share-owner")


@pytest.fixture
def stranger(db):
    user = UserFactory(username="share-stranger@example.com")
    return InstructorFactory(user=user, full_legal_name="Share Stranger", instructor_slug="share-stranger")


@pytest.fixture
def draft(owner):
    return ClassOfferingFactory(instructor=owner, slug="share-draft", status=ClassOffering.Status.DRAFT)


@pytest.fixture
def cms_admin_user(db):
    """A plain member holding the CLASS_APPROVER capability (a CMS Administrator)."""
    from membership.models import AdminCapability, Member
    from tests.membership.factories import MembershipPlanFactory

    MembershipPlanFactory()
    user = UserFactory(username="share-cms@example.com")
    Member.objects.get(user=user).admin_capabilities.create(capability=AdminCapability.Capability.CLASS_APPROVER)
    return user


def _preview(client, offering: ClassOffering, **params: str):
    return client.get(reverse("classes:class_preview", kwargs={"pk": offering.pk}), params)


def _set_access(client, offering: ClassOffering, access: str):
    return client.post(reverse("classes:class_share_access", kwargs={"pk": offering.pk}), {"access": access})


def _reset(client, offering: ClassOffering):
    return client.post(reverse("classes:class_share_reset", kwargs={"pk": offering.pk}))


def _shared_page(client, token: str):
    return client.get(reverse("classes:class_shared_preview", kwargs={"token": token}))


def describe_the_access_control_on_the_preview():
    def it_shows_private_selected_and_no_link_by_default(owner, draft, client):
        client.force_login(owner.user)
        html = _preview(client, draft).content.decode()
        assert "data-share-access-form" in html
        assert '<option value="private" selected>Private (you and admins)</option>' in html
        assert '<option value="link">Anyone with the link</option>' in html
        assert "data-copy-link-url" not in html
        assert "data-share-reset" not in html

    def it_gives_the_select_a_real_submit_button_for_no_js(owner, draft, client):
        client.force_login(owner.user)
        html = _preview(client, draft).content.decode()
        assert 'name="access" @change="$el.form.requestSubmit()"' in html
        assert 'type="submit"' in html and "data-share-access-submit" in html

    def it_shows_the_link_copy_and_reset_once_shared(owner, draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        client.force_login(owner.user)
        html = _preview(client, draft).content.decode()
        assert '<option value="link" selected>Anyone with the link</option>' in html
        assert f'value="{draft.share_url}"' in html
        assert "readonly" in html and "data-copy-link-button" in html
        assert "Anyone with the link can see this page." in html
        assert "data-share-reset" in html
        assert "confirm_id" not in html  # the modal rendered, not its parameters
        assert reverse("classes:class_share_reset", kwargs={"pk": draft.pk}) in html

    def it_is_offered_to_an_admin(admin_user, draft, client):
        client.force_login(admin_user)
        assert "data-share-access-form" in _preview(client, draft).content.decode()

    def it_is_offered_to_a_cms_administrator(cms_admin_user, draft, client):
        client.force_login(cms_admin_user)
        assert "data-share-access-form" in _preview(client, draft).content.decode()

    def it_is_not_in_the_framed_preview(owner, draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        client.force_login(owner.user)
        html = _preview(client, draft, framed="1").content.decode()
        assert "data-share-access-form" not in html
        assert "data-share-reset" not in html

    def it_is_not_in_the_reviewer_token_preview(draft, client):
        row = ClassApproval.objects.create(class_offering=draft, role=ClassApproval.Role.ADMIN)
        html = client.get(reverse("classes:class_review_preview", kwargs={"token": row.token})).content.decode()
        assert "data-preview-banner" in html
        assert "data-share-access-form" not in html


def describe_changing_access():
    def it_shares_by_link_and_returns_to_the_preview(owner, draft, client):
        client.force_login(owner.user)
        response = _set_access(client, draft, "link")
        assert response.status_code == 302
        assert response.url == reverse("classes:class_preview", kwargs={"pk": draft.pk})
        draft.refresh_from_db()
        assert draft.is_shared_by_link

    def it_kills_the_link_when_set_back_to_private(owner, draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        old = draft.share_token
        client.force_login(owner.user)
        assert _set_access(client, draft, "private").status_code == 302
        draft.refresh_from_db()
        assert draft.share_token is None
        client.logout()
        assert _shared_page(client, old).status_code == 404

    def it_issues_a_new_link_when_shared_again(owner, draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        old = draft.share_token
        client.force_login(owner.user)
        _set_access(client, draft, "private")
        _set_access(client, draft, "link")
        draft.refresh_from_db()
        assert draft.share_token not in (None, old)
        client.logout()
        assert _shared_page(client, old).status_code == 404
        assert _shared_page(client, draft.share_token).status_code == 200

    def it_refuses_an_unknown_choice(owner, draft, client):
        client.force_login(owner.user)
        assert _set_access(client, draft, "everyone").status_code == 400
        draft.refresh_from_db()
        assert draft.share_token is None

    def it_refuses_a_post_with_no_choice(owner, draft, client):
        client.force_login(owner.user)
        response = client.post(reverse("classes:class_share_access", kwargs={"pk": draft.pk}))
        assert response.status_code == 400
        draft.refresh_from_db()
        assert draft.share_token is None

    def it_is_post_only(owner, draft, client):
        client.force_login(owner.user)
        assert client.get(reverse("classes:class_share_access", kwargs={"pk": draft.pk})).status_code == 405

    def it_refuses_someone_who_cannot_preview_the_class(stranger, draft, client):
        client.force_login(stranger.user)
        assert _set_access(client, draft, "link").status_code == 403
        draft.refresh_from_db()
        assert draft.share_token is None

    def it_sends_a_logged_out_visitor_to_log_in(draft, client):
        response = _set_access(client, draft, "link")
        assert response.status_code == 302
        assert "login" in response.url
        draft.refresh_from_db()
        assert draft.share_token is None


def describe_reset_link():
    def it_issues_a_new_link_and_the_old_one_404s(owner, draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        old = draft.share_token
        client.force_login(owner.user)
        response = _reset(client, draft)
        assert response.status_code == 302
        assert response.url == reverse("classes:class_preview", kwargs={"pk": draft.pk})
        draft.refresh_from_db()
        assert draft.share_token not in (None, old)
        client.logout()
        assert _shared_page(client, old).status_code == 404
        assert _shared_page(client, draft.share_token).status_code == 200

    def it_refuses_a_private_class(owner, draft, client):
        client.force_login(owner.user)
        assert _reset(client, draft).status_code == 400
        draft.refresh_from_db()
        assert draft.share_token is None

    def it_is_post_only(owner, draft, client):
        client.force_login(owner.user)
        assert client.get(reverse("classes:class_share_reset", kwargs={"pk": draft.pk})).status_code == 405

    def it_refuses_someone_who_cannot_preview_the_class(stranger, draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        token = draft.share_token
        client.force_login(stranger.user)
        assert _reset(client, draft).status_code == 403
        draft.refresh_from_db()
        assert draft.share_token == token


def describe_the_shared_page():
    def it_shows_a_draft_to_a_logged_out_visitor(draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        response = _shared_page(client, draft.share_token)
        html = response.content.decode()
        assert response.status_code == 200
        assert draft.title in html
        assert "data-preview-banner" in html
        assert f"Status: {draft.get_status_display()}." in html

    def it_carries_no_edit_or_share_controls(owner, draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        html = _shared_page(client, draft.share_token).content.decode()
        assert "data-share-access-form" not in html
        assert "data-copy-link-url" not in html
        assert "data-share-reset" not in html
        assert 'title="Edit Class"' not in html

    def it_is_noindex_even_for_a_published_class(owner, client):
        live = ClassOfferingFactory(instructor=owner, slug="share-live", status=ClassOffering.Status.PUBLISHED)
        live.set_link_sharing(anyone_with_link=True)
        html = _shared_page(client, live.share_token).content.decode()
        assert NOINDEX in html

    def it_gives_a_logged_in_category_editor_no_adjust_tool(admin_user, owner, client):
        category = CategoryFactory()
        category.hero_image = SimpleUploadedFile("hero.gif", _GIF, content_type="image/gif")
        category.save()
        offering = ClassOfferingFactory(
            instructor=owner, slug="share-hero", status=ClassOffering.Status.DRAFT, image="", category=category
        )
        offering.set_link_sharing(anyone_with_link=True)
        client.force_login(admin_user)
        html = _shared_page(client, offering.share_token).content.decode()
        assert "heroPlacement({" not in html
        assert 'title="Adjust Placement"' not in html
        assert 'title="Edit Class"' not in html

    def it_returns_404_for_a_made_up_token(db, client):
        assert _shared_page(client, "not-a-real-token").status_code == 404

    def it_returns_404_for_the_class_number(draft, client):
        draft.set_link_sharing(anyone_with_link=True)
        assert _shared_page(client, str(draft.pk)).status_code == 404

    def it_never_opens_with_the_review_token(draft, client):
        row = ClassApproval.objects.create(class_offering=draft, role=ClassApproval.Role.ADMIN)
        assert _shared_page(client, row.token).status_code == 404
