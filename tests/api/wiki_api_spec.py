"""BDD specs for ``/api/v1/wiki/``: Member Wiki pages through the FOG API (#1567).

Fog admins list, read, create and edit pages and upload body photos. Writes run the
editor's own form and model methods, so revisions, authorship and the activity log match
an editor save; bodies are cleaned as the editor cleans them.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.models import SiteActivity
from membership.api_views import FIXED_ON_EDIT_REFUSAL, NO_AUTHOR
from membership.models import Member, WikiError, WikiPage, WikiRevision
from tests.membership.factories import GuildFactory, WikiPageFactory, tiny_png_bytes

pytestmark = pytest.mark.django_db

URL = "/api/v1/wiki/"


def _detail(page: WikiPage) -> str:
    return f"{URL}{page.pk}/"


def _image_url(page: WikiPage) -> str:
    return f"{_detail(page)}image/"


def _png(name: str = "diagram.png") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, tiny_png_bytes(), content_type="image/png")


def _superuser_client() -> APIClient:
    superuser = User.objects.create_superuser(username="wikisuper", password="x", email="wikisuper@example.com")
    # Signing up provisions a member; this caller is the account a superuser can have without one.
    Member.objects.filter(user=superuser).delete()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=superuser).key}")
    return client


def describe_permissions():
    def _calls(page: WikiPage) -> list[tuple[str, str, dict]]:
        return [
            ("get", URL, {}),
            ("post", URL, {"title": "New", "kind": "howto", "body": "<p>x</p>"}),
            ("get", _detail(page), {}),
            ("patch", _detail(page), {"title": "Changed"}),
            ("post", _image_url(page), {}),
        ]

    def it_refuses_a_member_on_every_route(member_client):
        page = WikiPageFactory(title="Kept")
        for method, url, payload in _calls(page):
            response = getattr(member_client, method)(url, payload, format="json")
            assert response.status_code == status.HTTP_403_FORBIDDEN, (method, url)
        assert list(WikiPage.objects.values_list("title", flat=True)) == ["Kept"]

    def it_refuses_an_unauthenticated_caller_on_every_route(api_client):
        page = WikiPageFactory()
        for method, url, payload in _calls(page):
            response = getattr(api_client, method)(url, payload, format="json")
            assert response.status_code == status.HTTP_401_UNAUTHORIZED, (method, url)

    def it_offers_no_put_or_delete(admin_client):
        page = WikiPageFactory()
        assert admin_client.put(_detail(page), {"title": "x"}, format="json").status_code == 405
        assert admin_client.delete(_detail(page)).status_code == 405

    def it_lets_a_superuser_with_no_member_read_but_not_write():
        client = _superuser_client()
        page = WikiPageFactory()
        assert client.get(URL).status_code == status.HTTP_200_OK
        created = client.post(URL, {"title": "Orphan", "kind": "howto", "body": "<p>x</p>"}, format="json")
        assert created.status_code == status.HTTP_403_FORBIDDEN
        assert created.json()["detail"] == NO_AUTHOR
        edited = client.patch(_detail(page), {"title": "Orphan"}, format="json")
        assert edited.status_code == status.HTTP_403_FORBIDDEN
        assert not WikiPage.objects.filter(title="Orphan").exists()


def describe_list():
    def it_lists_each_page_with_its_summary_fields(admin_client):
        guild = GuildFactory()
        page = WikiPageFactory(title="Kiln Firing", guild=guild, kind=WikiPage.Kind.MACHINE)

        rows = admin_client.get(URL).json()["results"]

        assert rows == [
            {
                "id": page.pk,
                "slug": page.slug,
                "title": "Kiln Firing",
                "kind": "machine",
                "guild": guild.pk,
                "status": "community",
                "url": f"http://testserver/wiki/p/{page.slug}/",
                "updated_at": rows[0]["updated_at"],
            }
        ]
        assert rows[0]["updated_at"]

    def it_leaves_out_archived_pages(admin_client):
        live = WikiPageFactory()
        WikiPageFactory(archived=True)
        assert [row["id"] for row in admin_client.get(URL).json()["results"]] == [live.pk]

    def it_filters_by_guild(admin_client):
        guild = GuildFactory()
        inside = WikiPageFactory(guild=guild)
        WikiPageFactory()
        rows = admin_client.get(URL, {"guild": guild.pk}).json()["results"]
        assert [row["id"] for row in rows] == [inside.pk]

    def it_filters_by_kind(admin_client):
        material = WikiPageFactory(kind=WikiPage.Kind.MATERIAL)
        WikiPageFactory(kind=WikiPage.Kind.HOWTO)
        rows = admin_client.get(URL, {"kind": "material"}).json()["results"]
        assert [row["id"] for row in rows] == [material.pk]

    def it_refuses_a_guild_that_is_not_an_id(admin_client):
        response = admin_client.get(URL, {"guild": "ceramics"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "guild" in response.json()

    def it_refuses_an_unknown_kind(admin_client):
        response = admin_client.get(URL, {"kind": "recipe"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "howto" in response.json()["kind"]

    def it_reads_every_page_in_a_fixed_number_of_queries(admin_client, django_assert_max_num_queries):
        WikiPageFactory.create_batch(5, guild=GuildFactory())
        with django_assert_max_num_queries(8):
            assert len(admin_client.get(URL).json()["results"]) == 5


def describe_retrieve():
    def it_returns_one_page_with_its_body_html(admin_client):
        page = WikiPageFactory(body="<p>How the <strong>portal</strong> works.</p>")
        data = admin_client.get(_detail(page)).json()
        assert data["id"] == page.pk
        assert data["body"] == "<p>How the <strong>portal</strong> works.</p>"

    def it_404s_an_unknown_page(admin_client):
        assert admin_client.get(f"{URL}999999/").status_code == status.HTTP_404_NOT_FOUND


def describe_create():
    def it_creates_a_page_as_the_editor_does(admin_client, admin_member):
        response = admin_client.post(
            URL,
            {"title": "How the Member Portal Works", "kind": "reference", "body": "<h2>Overview</h2><p>Text.</p>"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        page = WikiPage.objects.get(pk=response.json()["id"])
        assert page.title == "How the Member Portal Works"
        assert page.kind == WikiPage.Kind.REFERENCE
        assert page.guild is None
        assert page.status == WikiPage.Status.COMMUNITY
        assert page.is_published
        assert page.created_by == admin_member
        assert page.updated_by == admin_member
        assert "<p>Text.</p>" in page.body
        assert response.json()["body"] == page.body
        revision = WikiRevision.objects.get(page=page)
        assert revision.author == admin_member
        activity = SiteActivity.objects.get(kind=SiteActivity.Kind.WIKI_PAGE_CREATED)
        assert activity.actor == admin_member.user

    def it_scopes_a_page_to_a_guild(admin_client):
        guild = GuildFactory()
        response = admin_client.post(
            URL, {"title": "Glaze Notes", "kind": "material", "guild": guild.pk, "body": "<p>x</p>"}, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["guild"] == guild.pk

    def it_refuses_a_duplicate_title_in_the_same_scope_with_the_editors_message(admin_client):
        WikiPageFactory(title="Laser Cutter")
        response = admin_client.post(URL, {"title": "laser cutter", "kind": "machine", "body": ""}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["title"] == [
            "A page called 'laser cutter' already exists space wide. Add to that one instead."
        ]
        assert WikiPage.objects.count() == 1

    def it_takes_the_same_title_in_another_scope(admin_client):
        WikiPageFactory(title="Laser Cutter")
        guild = GuildFactory()
        response = admin_client.post(
            URL, {"title": "Laser Cutter", "kind": "machine", "guild": guild.pk, "body": ""}, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED

    def it_refuses_what_the_editor_form_refuses(admin_client):
        response = admin_client.post(URL, {"title": "Edit", "kind": "document", "body": ""}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert set(response.json()) == {"title", "kind"}
        assert not WikiPage.objects.exists()

    def it_cleans_the_body_html_as_the_editor_does(admin_client):
        response = admin_client.post(
            URL,
            {
                "title": "Cleaned",
                "kind": "howto",
                "body": '<p>Safe</p><script>alert(1)</script><img src="https://evil.example/x.png">',
            },
            format="json",
        )
        body = WikiPage.objects.get(pk=response.json()["id"]).body
        assert "<p>Safe</p>" in body
        assert "<script" not in body
        assert "evil.example" not in body

    def it_stores_a_markdown_body_as_text_without_converting_it(admin_client):
        response = admin_client.post(
            URL, {"title": "Markdown", "kind": "howto", "body": "## Heading\n\n**bold**"}, format="json"
        )
        body = WikiPage.objects.get(pk=response.json()["id"]).body
        assert "<h2" not in body
        assert "<strong>" not in body
        assert "## Heading" in body


def describe_partial_update():
    def it_edits_title_and_body_through_apply_edit_with_a_note(admin_client, admin_member):
        page = WikiPageFactory(title="Old", body="<p>Before</p>")
        response = admin_client.patch(
            _detail(page), {"title": "Fresh Title", "body": "<p>After</p>", "note": "Diagrams added"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        page.refresh_from_db()
        assert page.title == "Fresh Title"
        assert page.body == "<p>After</p>"
        assert page.updated_by == admin_member
        revision = page.revisions.get()
        assert (revision.title, revision.body, revision.note, revision.author) == (
            "Old",
            "<p>Before</p>",
            "Diagrams added",
            admin_member,
        )
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.WIKI_PAGE_EDITED).count() == 1
        assert response.json()["title"] == "Fresh Title"

    def it_keeps_a_saved_body_exactly_when_only_the_title_changes(admin_client):
        page = WikiPageFactory(body="## A Markdown page\n\nOlder text.")
        admin_client.patch(_detail(page), {"title": "Renamed"}, format="json")
        page.refresh_from_db()
        assert (page.title, page.body) == ("Renamed", "## A Markdown page\n\nOlder text.")

    def it_keeps_the_title_when_only_the_body_changes(admin_client):
        page = WikiPageFactory(title="Stays")
        admin_client.patch(_detail(page), {"body": "<p>New body</p>"}, format="json")
        page.refresh_from_db()
        assert (page.title, page.body) == ("Stays", "<p>New body</p>")

    def it_cleans_the_new_body_as_the_editor_does(admin_client):
        page = WikiPageFactory()
        admin_client.patch(_detail(page), {"body": "<p>Ok</p><script>bad()</script>"}, format="json")
        page.refresh_from_db()
        assert "<script" not in page.body

    def it_keeps_a_green_check_as_an_admin_edit_in_the_editor_does(admin_client):
        page = WikiPageFactory(verified=True)
        admin_client.patch(_detail(page), {"body": "<p>Checked</p>"}, format="json")
        page.refresh_from_db()
        assert page.status == WikiPage.Status.GUILD_VERIFIED
        assert page.last_checked_at is not None

    def it_does_not_stamp_an_official_page_as_checked(admin_client):
        page = WikiPageFactory(official=True)
        admin_client.patch(_detail(page), {"body": "<p>Policy</p>"}, format="json")
        page.refresh_from_db()
        assert page.status == WikiPage.Status.OFFICIAL
        assert page.last_checked_at is None

    def it_refuses_an_archived_page_with_the_models_message(admin_client):
        page = WikiPageFactory(archived=True, title="Gone")
        response = admin_client.patch(_detail(page), {"title": "Back"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "archived" in response.json()["detail"]
        page.refresh_from_db()
        assert page.title == "Gone"

    def it_refuses_a_reserved_title(admin_client):
        page = WikiPageFactory(title="Fine")
        response = admin_client.patch(_detail(page), {"title": "Search"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "title" in response.json()

    def it_refuses_kind_and_guild_by_name_and_changes_nothing(admin_client):
        page = WikiPageFactory(title="Filed", kind=WikiPage.Kind.HOWTO)
        guild = GuildFactory()
        response = admin_client.patch(
            _detail(page), {"title": "Moved", "kind": "material", "guild": guild.pk}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "kind": [FIXED_ON_EDIT_REFUSAL.format(field="kind")],
            "guild": [FIXED_ON_EDIT_REFUSAL.format(field="guild")],
        }
        page.refresh_from_db()
        assert (page.title, page.kind, page.guild) == ("Filed", WikiPage.Kind.HOWTO, None)
        assert not page.revisions.exists()

    def it_refuses_a_guild_sent_alone(admin_client):
        page = WikiPageFactory()
        response = admin_client.patch(_detail(page), {"guild": None}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert set(response.json()) == {"guild"}

    def it_takes_a_multipart_patch(admin_client):
        page = WikiPageFactory(title="Form", body="<p>Kept</p>")
        response = admin_client.patch(_detail(page), {"note": "Form post"}, format="multipart")
        assert response.status_code == status.HTTP_200_OK
        page.refresh_from_db()
        assert (page.title, page.body) == ("Form", "<p>Kept</p>")


def describe_image_upload():
    def it_stores_the_photo_under_wiki_body_and_answers_its_src(admin_client):
        page = WikiPageFactory()
        response = admin_client.post(_image_url(page), {"image": _png()}, format="multipart")
        assert response.status_code == status.HTTP_201_CREATED
        assert "/wiki/body/" in response.json()["src"]

    def it_answers_a_src_that_survives_a_body_patch(admin_client):
        page = WikiPageFactory()
        src = admin_client.post(_image_url(page), {"image": _png()}, format="multipart").json()["src"]
        admin_client.patch(_detail(page), {"body": f'<p>Diagram</p><p><img src="{src}" alt="Flow"></p>'}, format="json")
        page.refresh_from_db()
        assert f'src="{src}"' in page.body

    def it_refuses_a_request_with_no_file(admin_client):
        response = admin_client.post(_image_url(WikiPageFactory()), {}, format="multipart")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["image"] == ["No file provided."]

    def it_refuses_an_oversize_file_at_the_editors_limit(admin_client, settings):
        settings.MAX_UPLOAD_IMAGE_BYTES = 10
        response = admin_client.post(_image_url(WikiPageFactory()), {"image": _png()}, format="multipart")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "or smaller" in response.json()["image"][0]

    def it_refuses_something_that_is_not_a_photo(admin_client):
        bogus = SimpleUploadedFile("x.png", b"not a png", content_type="image/png")
        response = admin_client.post(_image_url(WikiPageFactory()), {"image": bogus}, format="multipart")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["image"] == ["That does not look like a photo."]

    def it_refuses_an_archived_page_as_an_edit_does_and_stores_nothing(admin_client, monkeypatch):
        page = WikiPageFactory(archived=True)
        stored = []
        monkeypatch.setattr(WikiPage, "store_body_image", staticmethod(lambda upload: stored.append(upload)))
        response = admin_client.post(_image_url(page), {"image": _png()}, format="multipart")
        edit = admin_client.patch(_detail(page), {"title": "Back"}, format="json")
        assert response.status_code == edit.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == edit.json()
        assert stored == []

    def it_404s_an_unknown_page(admin_client):
        response = admin_client.post(f"{URL}999999/image/", {"image": _png()}, format="multipart")
        assert response.status_code == status.HTTP_404_NOT_FOUND


def describe_store_body_image():
    def it_names_the_limit_in_megabytes(settings):
        settings.MAX_UPLOAD_IMAGE_BYTES = 5 * 1024 * 1024
        big = SimpleUploadedFile("big.png", b"x" * (5 * 1024 * 1024 + 1), content_type="image/png")
        with pytest.raises(WikiError, match="Photo must be 5 MB or smaller."):
            WikiPage.store_body_image(big)

    def it_refuses_a_file_with_no_size():
        upload = _png()
        upload.size = None
        with pytest.raises(WikiError, match="or smaller"):
            WikiPage.store_body_image(upload)


def describe_the_wiki_in_the_admins_and_chosen_people_state():
    """#1815: the API answers a caller the state leaves out with its usual 403 JSON; admins still read."""

    def it_still_answers_an_admin():
        from tests.features import for_chosen_people

        for_chosen_people("wiki")
        WikiPageFactory()
        assert _superuser_client().get(URL).status_code == status.HTTP_200_OK

    def it_refuses_a_member_token_with_403_json(member_client):
        from tests.features import for_chosen_people

        for_chosen_people("wiki")
        response = member_client.get(URL)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "detail" in response.json()
