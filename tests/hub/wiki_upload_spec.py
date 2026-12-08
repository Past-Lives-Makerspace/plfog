"""BDD specs for Upload A File on the Member Wiki (#1532).

A PDF, a photo or a document uploaded from the wiki home, a guild landing or the guild page's
Wiki tab becomes a File or document page of its own, whose first attachment is the file. Covers
the page form and its POST, every refusal, the scope prefills, the publish rule, the reading
page's hero per type, the editor's prompt, the Files And Documents group, the chooser card, the
three entry points and the quick add that now takes a document.
"""

from __future__ import annotations

from io import BytesIO
from unittest.mock import PropertyMock, patch

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import SiteActivity
from hub.forms import WikiPageCreateForm, WikiUploadForm
from membership.models import Member, WikiAttachment, WikiPage, WikiRevision
from membership.wiki_guild import landing_count_line
from tests.features import turn_on
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MembershipPlanFactory,
    WikiAttachmentFactory,
    WikiPageFactory,
)

pytestmark = pytest.mark.django_db

UPLOAD_URL = "/wiki/upload/"


@pytest.fixture(autouse=True)
def _wiki_on(db):
    return turn_on("wiki")


def _member_user(username: str, *, fog_role: str = Member.FogRole.MEMBER, status: str = Member.Status.ACTIVE) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.status = status
    member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    return user


def _login(client: Client, username: str, **kwargs: str) -> User:
    user = _member_user(username, **kwargs)
    client.login(username=username, password="pass")
    return user


def _pdf(name: str = "Cone_Temperature_Chart.pdf", size: int = 0) -> SimpleUploadedFile:
    body = b"%PDF-1.4 cone chart" + b"0" * size
    return SimpleUploadedFile(name, body, content_type="application/pdf")


def _jpg(name: str = "glaze-test.jpg") -> SimpleUploadedFile:
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (32, 32), (90, 140, 200)).save(buf, "JPEG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/jpeg")


def _post(client: Client, *, file: SimpleUploadedFile | None, title: str, guild: str = "") -> object:
    data: dict[str, object] = {"upload-title": title, "upload-guild": guild}
    if file is not None:
        data["upload-file"] = file
    return client.post(UPLOAD_URL, data)


def _doc_page(*, guild=None, file: SimpleUploadedFile | None = None, body: str = "", **kwargs) -> WikiPage:
    page = WikiPageFactory(kind=WikiPage.Kind.DOCUMENT, guild=guild, body=body, **kwargs)
    WikiAttachment(page=page, label=page.title, file=file or _pdf(), sort_order=0).save()
    return page


def describe_the_route():
    def it_lives_at_wiki_upload():
        assert reverse("hub_wiki_upload") == UPLOAD_URL


def describe_the_upload_page():
    def it_renders_the_three_fields_under_a_wiki_breadcrumb(client: Client):
        _login(client, "up_page")
        response = client.get(UPLOAD_URL)
        html = response.content.decode()
        assert response.status_code == 200
        assert '<nav class="pl-wp-breadcrumbs" aria-label="Breadcrumb"><a href="/wiki/">Wiki</a></nav>' in html
        assert "Upload A File" in html
        assert 'name="upload-file"' in html
        assert 'name="upload-title"' in html
        assert 'name="upload-guild"' in html
        assert "cls-image-upload-zone" in html
        assert "Documents up to 25 MB, photos up to 10 MB." in html
        # The accept list is the validator's own, never a literal in the template.
        assert 'accept="image/*,.csv,.doc,.docx,.md,.odt,.pdf,.ppt,.pptx,.rtf,.txt,.xls,.xlsx"' in html
        # The house busy lock: one tap disables Upload until the page leaves.
        assert 'data-pl-busy-submit data-pl-busy-label="Uploading..."' in html
        assert '<button type="submit" class="pl-btn pl-btn--primary" data-pl-busy>Upload</button>' in html
        assert "window.plBusySubmitBound" in html
        # Rule 16: the drop zone pairs with the size bubble.
        assert (
            '<span class="pl-help__bubble">Documents up to 25 MB, photos up to 10 MB. Anything bigger is turned away.</span>'
            in html
        )
        # On the page, Cancel goes back to the wiki rather than closing a modal.
        assert 'href="/wiki/" class="pl-btn pl-btn--secondary">Cancel</a>' in html

    def it_offers_space_wide_and_the_members_guilds(client: Client):
        user = _login(client, "up_choices")
        joined = GuildFactory(name="Ceramics Guild")
        GuildFactory(name="Not Mine Guild")
        GuildMembershipFactory(guild=joined, member=user.member)
        choices = client.get(UPLOAD_URL).context["wiki_upload_form"].fields["guild"].choices
        assert choices == [("", "Space wide (the whole makerspace)"), (str(joined.pk), "Ceramics Guild")]

    def it_offers_an_admin_every_guild(client: Client):
        _login(client, "up_admin_choices", fog_role=Member.FogRole.ADMIN)
        one, two = GuildFactory(name="Alpha Guild"), GuildFactory(name="Beta Guild")
        choices = client.get(UPLOAD_URL).context["wiki_upload_form"].fields["guild"].choices
        assert {str(one.pk), str(two.pk)} <= {key for key, _label in choices}

    def describe_the_scope_prefill():
        def it_takes_the_guild_from_the_query(client: Client):
            user = _login(client, "up_prefill_query")
            first, second = GuildFactory(slug="ceramics"), GuildFactory(slug="tech")
            GuildMembershipFactory(guild=first, member=user.member)
            GuildMembershipFactory(guild=second, member=user.member)
            form = client.get(UPLOAD_URL, {"guild": "tech"}).context["wiki_upload_form"]
            assert form.initial["guild"] == str(second.pk)

        def it_takes_the_members_only_guild(client: Client):
            user = _login(client, "up_prefill_only")
            guild = GuildFactory()
            GuildMembershipFactory(guild=guild, member=user.member)
            assert client.get(UPLOAD_URL).context["wiki_upload_form"].initial["guild"] == str(guild.pk)

        def it_asks_a_member_of_several_guilds(client: Client):
            user = _login(client, "up_prefill_several")
            for _ in range(2):
                GuildMembershipFactory(guild=GuildFactory(), member=user.member)
            assert client.get(UPLOAD_URL).context["wiki_upload_form"].initial["guild"] == ""

        def it_ignores_a_guild_the_member_has_not_joined(client: Client):
            _login(client, "up_prefill_foreign")
            GuildFactory(slug="elsewhere")
            assert client.get(UPLOAD_URL, {"guild": "elsewhere"}).context["wiki_upload_form"].initial["guild"] == ""

    def it_tells_an_inactive_member_why_they_cannot_write(client: Client):
        _login(client, "up_inactive", status=Member.Status.INVITED)
        response = client.get(UPLOAD_URL)
        assert response.status_code == 200
        assert b"Your membership needs to be active to write here." in response.content
        assert b'name="upload-file"' not in response.content

    def it_sends_a_visitor_to_sign_in(client: Client):
        response = client.get(UPLOAD_URL)
        assert response.status_code == 302
        assert "login" in response["Location"]


def describe_uploading_a_file():
    @pytest.mark.parametrize(
        ("upload", "type_label"),
        [
            (lambda: _pdf(), "PDF"),
            (lambda: _jpg(), "Photo"),
            (
                lambda: SimpleUploadedFile(
                    "Blade_Change.docx",
                    b"PK word",
                    content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ),
                "Word",
            ),
        ],
    )
    def it_makes_a_file_page_whose_first_attachment_is_the_file(client: Client, upload, type_label):
        user = _login(client, f"up_ok_{type_label.lower()}")
        guild = GuildFactory(name="Ceramics Guild")
        GuildMembershipFactory(guild=guild, member=user.member)
        response = _post(client, file=upload(), title="Cone Chart", guild=str(guild.pk))

        page = WikiPage.objects.get(title="Cone Chart")
        assert response.status_code == 302
        assert response["Location"] == page.get_absolute_url()
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            "Uploaded. Add a line about what it is, if you like."
        ]
        assert page.kind == WikiPage.Kind.DOCUMENT
        assert page.guild == guild
        assert page.created_by == user.member
        attachment = page.attachments.get()
        assert attachment.label == "Cone Chart"
        assert attachment.uploaded_by == user.member
        assert attachment.sort_order == 0
        assert attachment.type_label == type_label
        assert "Cone Chart" in page.search_text
        # Through create_page: a first revision and the activity row.
        assert WikiRevision.objects.filter(page=page).count() == 1
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.WIKI_PAGE_CREATED).count() == 1

    def it_counts_as_written_and_never_waits_for_someone(client: Client):
        _login(client, "up_written")
        _post(client, file=_pdf(), title="Firing Log")
        page = WikiPage.objects.get(title="Firing Log")
        assert WikiPage.objects.written().filter(pk=page.pk).exists()
        home = client.get(reverse("hub_wiki_home"))
        assert page not in home.context["waiting_pages"]

    def it_files_a_space_wide_upload_with_no_guild(client: Client):
        _login(client, "up_space")
        _post(client, file=_pdf(), title="House Rules Scan")
        assert WikiPage.objects.get(title="House Rules Scan").guild is None

    def it_lets_an_admin_file_in_any_guild(client: Client):
        _login(client, "up_admin_any", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory()
        response = _post(client, file=_pdf(), title="Admin Upload", guild=str(guild.pk))
        assert response.status_code == 302
        assert WikiPage.objects.get(title="Admin Upload").guild == guild

    def it_strips_the_title(client: Client):
        _login(client, "up_strip")
        _post(client, file=_pdf(), title="  Glaze Recipes  ")
        assert WikiPage.objects.filter(title="Glaze Recipes").exists()

    def describe_the_publish_rule():
        """An upload lands live and Community whoever makes it, exactly as a New Page does."""

        def _lead(user):
            guild = GuildFactory(guild_lead=user.member)
            GuildMembershipFactory(guild=guild, member=user.member)
            return guild

        def _staff(user):
            guild = GuildFactory()
            GuildMembershipFactory(guild=guild, member=user.member)
            GuildStaffMembershipFactory(guild=guild, member=user.member)
            return guild

        def _joined(user):
            guild = GuildFactory()
            GuildMembershipFactory(guild=guild, member=user.member)
            return guild

        @pytest.mark.parametrize(
            ("who", "fog_role", "make_guild"),
            [
                ("member", Member.FogRole.MEMBER, _joined),
                ("lead", Member.FogRole.MEMBER, _lead),
                ("staff", Member.FogRole.MEMBER, _staff),
                ("admin", Member.FogRole.ADMIN, _joined),
                ("space", Member.FogRole.MEMBER, None),
            ],
        )
        def it_lands_community_and_live_for_everyone(client: Client, who, fog_role, make_guild):
            user = _login(client, f"up_pub_{who}", fog_role=fog_role)
            guild = make_guild(user) if make_guild else None
            _post(client, file=_pdf(), title=f"{who} file", guild=str(guild.pk) if guild else "")
            page = WikiPage.objects.get(title=f"{who} file")
            assert page.status == WikiPage.Status.COMMUNITY
            assert page.is_published is True
            assert page.verified_by is None

    def describe_the_refusals():
        def it_refuses_a_type_the_wiki_does_not_take(client: Client):
            _login(client, "up_bad_type")
            response = _post(
                client,
                file=SimpleUploadedFile("tool.exe", b"MZ", content_type="application/octet-stream"),
                title="Tool",
            )
            assert response.status_code == 200
            assert "Unsupported file type" in response.content.decode()
            assert not WikiPage.objects.filter(title="Tool").exists()

        def it_refuses_an_oversize_file(client: Client, settings):
            settings.MAX_UPLOAD_DOCUMENT_BYTES = 10
            _login(client, "up_big")
            response = _post(client, file=_pdf(size=50), title="Too Big")
            assert response.status_code == 200
            assert "File must be 0 MB or smaller." in response.content.decode()
            assert not WikiPage.objects.filter(title="Too Big").exists()

        def it_refuses_a_missing_file(client: Client):
            _login(client, "up_nofile")
            response = _post(client, file=None, title="Nothing")
            assert response.status_code == 200
            assert "Choose a file first." in response.content.decode()

        def it_refuses_a_title_that_clashes_in_its_scope(client: Client):
            _login(client, "up_clash")
            WikiPageFactory(title="Cone Chart")
            response = _post(client, file=_pdf(), title="cone chart")
            assert response.status_code == 200
            assert "A page called &#x27;cone chart&#x27; already exists space wide." in response.content.decode()
            assert WikiPage.objects.filter(title__iexact="cone chart").count() == 1
            assert not WikiAttachment.objects.exists()

        def it_refuses_a_reserved_title(client: Client):
            _login(client, "up_reserved")
            response = _post(client, file=_pdf(), title="Upload")
            assert "That name is reserved. Pick another title." in response.content.decode()

        def it_answers_a_guild_the_member_has_not_joined_with_a_403(client: Client):
            _login(client, "up_foreign")
            guild = GuildFactory()
            response = _post(client, file=_pdf(), title="Sneaky", guild=str(guild.pk))
            assert response.status_code == 403
            assert "You can only file it in a guild you have joined." in response.content.decode()
            assert not WikiPage.objects.filter(title="Sneaky").exists()

        def it_forbids_an_inactive_member(client: Client):
            _login(client, "up_post_inactive", status=Member.Status.INVITED)
            response = _post(client, file=_pdf(), title="Lapsed")
            assert response.status_code == 403
            assert not WikiPage.objects.exists()

        def it_sends_a_visitor_to_sign_in(client: Client):
            response = _post(client, file=_pdf(), title="Anon")
            assert response.status_code == 302
            assert "login" in response["Location"]
            assert not WikiPage.objects.exists()


def describe_the_file_page():
    def _html(client: Client, page: WikiPage) -> str:
        response = client.get(page.get_absolute_url())
        assert response.status_code == 200
        return response.content.decode()

    def it_shows_a_pdf_in_the_browsers_viewer_with_open(client: Client):
        _login(client, "hero_pdf")
        page = _doc_page(title="Cone Chart")
        url = page.attachments.get().file.url
        html = _html(client, page)
        assert f'<iframe class="pl-wp-doc__frame" data-src="{url}" title="Cone Chart" x-data' in html
        assert f' src="{url}"' not in html
        assert (
            f'<a href="{url}" target="_blank" rel="noopener" class="pl-btn pl-btn--secondary pl-btn--sm">Open</a>'
            in html
        )
        assert ">Download</a>" not in html
        assert '<span class="pl-wp-filechip">PDF</span>' in html

    def it_shows_a_photo_inline_and_opens_it_on_a_tap(client: Client):
        _login(client, "hero_photo")
        page = _doc_page(title="Glaze Board", file=_jpg())
        url = page.attachments.get().file.url
        html = _html(client, page)
        assert f'class="pl-wp-doc__photo"><img src="{url}" alt="Glaze Board"></a>' in html
        assert "pl-wp-doc__frame" not in html
        assert ">Open</a>" in html

    def it_shows_a_document_as_the_bar_alone_with_download(client: Client):
        _login(client, "hero_docx")
        page = _doc_page(
            title="Blade Steps", file=SimpleUploadedFile("Blade_Steps.docx", b"PK", content_type="application/msword")
        )
        url = page.attachments.get().file.url
        html = _html(client, page)
        assert "pl-wp-doc__frame" not in html
        assert "pl-wp-doc__photo" not in html
        assert f'<a href="{url}" hx-boost="false" class="pl-btn pl-btn--primary pl-btn--sm">Download</a>' in html
        assert '<span class="pl-wp-filechip">Word</span>' in html

    def it_names_the_file_its_size_and_who_uploaded_it(client: Client):
        user = _login(client, "hero_bar")
        page = _doc_page(title="Firing Log")
        attachment = page.attachments.get()
        attachment.uploaded_by = user.member
        attachment.save()
        html = _html(client, page)
        assert f"{attachment.file_name} &middot; {attachment.size_label} &middot; uploaded " in html
        assert f"by {user.member.display_name}</span>" in html

    def it_lists_only_the_further_attachments_under_files_and_photos(client: Client):
        _login(client, "hero_twice")
        page = _doc_page(title="Kiln Manual")
        WikiAttachmentFactory(page=page, label="Wiring Diagram", sort_order=1)
        response = client.get(page.get_absolute_url())
        assert response.context["doc_hero"] == page.attachments.first()
        assert [item.label for item in response.context["file_attachments"]] == ["Wiring Diagram"]

    def it_says_nothing_else_is_attached_rather_than_nothing_at_all(client: Client):
        _login(client, "hero_alone")
        html = _html(client, _doc_page(title="Cone Chart"))
        assert "Nothing else here yet. Add photos or files that go with this one." in html
        assert "Nothing attached yet." not in html

    def it_reads_like_any_page_once_its_file_is_deleted(client: Client):
        _login(client, "hero_gone")
        page = WikiPageFactory(kind=WikiPage.Kind.DOCUMENT, title="Lost File", body="")
        html = _html(client, page)
        assert "pl-wp-doc" not in html
        assert "<iframe" not in html
        assert "Nothing attached yet." in html
        assert "Nobody has written this one yet." in html

    def it_shows_no_hero_when_the_first_row_is_a_link(client: Client):
        _login(client, "hero_link")
        page = WikiPageFactory(kind=WikiPage.Kind.DOCUMENT, title="Link First")
        WikiAttachmentFactory(page=page, sort_order=0)
        assert client.get(page.get_absolute_url()).context["doc_hero"] is None

    def it_shows_no_hero_on_a_page_of_another_kind(client: Client):
        _login(client, "hero_kind")
        page = WikiPageFactory(kind=WikiPage.Kind.HOWTO)
        WikiAttachmentFactory(page=page, as_file=True)
        response = client.get(page.get_absolute_url())
        assert response.context["doc_hero"] is None
        assert len(response.context["file_attachments"]) == 1

    def describe_the_prompt_under_the_file():
        def it_asks_an_editor_while_the_body_is_empty(client: Client):
            _login(client, "prompt_editor")
            page = _doc_page(title="Prompted")
            html = _html(client, page)
            assert "Nobody has said what this file is for yet." in html
            assert f'href="{reverse("hub_wiki_edit", args=[page.slug])}">Add a line</a>' in html
            # Said once: the body's own invitation is left out, and its swap target stays.
            assert "Nobody has written this one yet." not in html
            assert '<div id="wiki-body"></div>' in html

        def it_goes_once_the_body_has_text(client: Client):
            _login(client, "prompt_written")
            page = _doc_page(title="Explained", body="<p>Use this for cone 6.</p>")
            html = _html(client, page)
            assert "Nobody has said what this file is for yet." not in html
            assert "Use this for cone 6." in html

        def it_says_nothing_to_a_reader_who_may_not_edit(client: Client):
            _login(client, "prompt_reader")
            page = _doc_page(title="Official File", status=WikiPage.Status.OFFICIAL)
            html = _html(client, page)
            assert "pl-wp-doc__bar" in html
            assert "Nobody has said what this file is for yet." not in html

    def it_reads_the_attachments_once(client: Client):
        _login(client, "hero_queries")
        page = _doc_page(title="Counted")
        with CaptureQueriesContext(connection) as ctx:
            client.get(page.get_absolute_url())
        attachment_reads = [q for q in ctx.captured_queries if 'FROM "membership_wikiattachment"' in q["sql"]]
        assert len(attachment_reads) == 1

    def it_says_photo_or_file_on_the_quick_add(client: Client):
        _login(client, "quick_labels")
        html = _html(client, WikiPageFactory())
        assert "+ Add A Photo Or File</button>" in html
        assert "Add File</button>" in html
        assert 'id="wiki-photo-title">Add A Photo Or File</h2>' in html
        assert 'capture="environment"' not in html
        assert 'name="photo" accept="image/*,.csv,.doc,' in html
        assert "Anything bigger is turned away.</span>" in html


def describe_the_quick_add():
    def it_files_a_pdf_under_the_files(client: Client):
        _login(client, "quick_pdf")
        page = WikiPageFactory()
        response = client.post(
            reverse("hub_wiki_quick_photo", args=[page.slug]), {"photo": _pdf("Spec.pdf"), "caption": "Spec sheet"}
        )
        assert response.status_code == 200
        assert [item.label for item in response.context["file_attachments"]] == ["Spec sheet"]
        assert response.context["photo_attachments"] == []
        assert "Added. Thanks." in response["HX-Trigger"]

    def it_puts_a_jpg_in_the_photos(client: Client):
        _login(client, "quick_jpg")
        page = WikiPageFactory()
        response = client.post(
            reverse("hub_wiki_quick_photo", args=[page.slug]), {"photo": _jpg(), "caption": "The setup"}
        )
        assert [item.label for item in response.context["photo_attachments"]] == ["The setup"]
        assert response.context["file_attachments"] == []

    def it_keeps_a_file_pages_own_file_out_of_the_swapped_card(client: Client):
        _login(client, "quick_hero")
        page = _doc_page(title="Kiln Chart")
        response = client.post(
            reverse("hub_wiki_quick_photo", args=[page.slug]), {"photo": _pdf("Extra.pdf"), "caption": "Extra"}
        )
        assert [item.label for item in response.context["file_attachments"]] == ["Extra"]
        assert response.context["doc_hero"] == page.attachments.first()


def describe_the_lists():
    def it_names_the_type_and_size_on_a_file_card(client: Client):
        _login(client, "list_card")
        guild = GuildFactory(name="Ceramics Guild")
        page = _doc_page(title="Cone Chart", guild=guild)
        size = page.attachments.get().size_label
        response = client.get(reverse("hub_wiki_search"), {"q": "Cone"})
        assert f"PDF {size} · Ceramics Guild" in response.content.decode()

    def it_groups_files_after_reference_on_the_guild_tab(client: Client):
        user = _login(client, "list_group")
        guild = GuildFactory()
        GuildMembershipFactory(guild=guild, member=user.member)
        WikiPageFactory(guild=guild, kind=WikiPage.Kind.REFERENCE, title="Cone Table")
        WikiPageFactory(guild=guild, kind=WikiPage.Kind.PROJECT, title="My Pot")
        _doc_page(guild=guild, title="Firing Log")
        response = client.get(reverse("hub_wiki_guild", args=[guild.slug]))
        labels = [group["label"] for group in response.context["wiki_tab_groups"]]
        assert labels == ["Reference", "Files And Documents", "Projects"]

    def it_names_a_file_pages_type_under_recently_updated(client: Client):
        _login(client, "list_recent")
        guild = GuildFactory()
        _doc_page(guild=guild, title="Firing Log")
        WikiPageFactory(guild=guild, title="Plain Page", updated_by=None)
        html = client.get(reverse("hub_wiki_guild", args=[guild.slug])).content.decode()
        recent = html.split("pl-wp-tab__recent", 1)[1].split("</div>", 1)[0]
        firing = recent.split("Firing Log</a>", 1)[1].split("</span>", 1)[0]
        plain = recent.split("Plain Page</a>", 1)[1].split("</span>", 1)[0]
        assert '<span class="hub-text-muted">PDF &middot; ' in firing
        assert "PDF" not in plain

    def it_counts_files_apart_on_the_landing(client: Client):
        _login(client, "list_count")
        guild = GuildFactory(name="Ceramics Guild")
        WikiPageFactory(guild=guild)
        _doc_page(guild=guild)
        _doc_page(guild=guild)
        response = client.get(reverse("hub_wiki_guild", args=[guild.slug]))
        assert response.context["landing_count_line"] == "1 page and 2 files from the Ceramics Guild."

    def it_spends_no_query_per_file_card_on_the_tab(client: Client):
        _login(client, "list_budget")
        small, large = GuildFactory(), GuildFactory()
        _doc_page(guild=small)
        for _ in range(5):
            _doc_page(guild=large)
        url = lambda guild: reverse("hub_wiki_guild", args=[guild.slug])  # noqa: E731
        client.get(url(small))
        with CaptureQueriesContext(connection) as small_ctx:
            client.get(url(small))
        with CaptureQueriesContext(connection) as large_ctx:
            client.get(url(large))
        assert len(large_ctx.captured_queries) == len(small_ctx.captured_queries)


def describe_landing_count_line():
    def it_counts_pages_alone_when_there_is_no_file():
        assert landing_count_line(None, 3) == "3 pages about the whole space."

    def it_names_pages_and_files_apart():
        assert landing_count_line(None, 4, 1) == "3 pages and 1 file about the whole space."

    def it_names_files_alone_when_every_page_is_one():
        assert landing_count_line(None, 2, 2) == "2 files about the whole space."


def describe_the_chooser_card():
    def it_offers_a_file_or_document_card_leading_to_the_upload(client: Client):
        _login(client, "card_chooser")
        response = client.get(reverse("hub_wiki_new"), {"guild": "ceramics"})
        html = response.content.decode()
        assert "A file or document" in html
        assert 'href="/wiki/upload/?guild=ceramics" class="hub-card pl-wp-starter"' in html

    def it_sends_the_editor_route_on_to_the_upload(client: Client):
        _login(client, "card_redirect")
        response = client.get(reverse("hub_wiki_create", args=["document"]), {"guild": "ceramics"})
        assert response.status_code == 302
        assert response["Location"] == "/wiki/upload/?guild=ceramics"

    def it_sends_the_bare_editor_route_on_too(client: Client):
        _login(client, "card_redirect_bare")
        assert client.get(reverse("hub_wiki_create", args=["document"]))["Location"] == UPLOAD_URL

    def it_has_no_draft_for_an_upload(client: Client):
        _login(client, "card_autosave")
        response = client.post(reverse("hub_wiki_new_autosave", args=["document"]), {"field": "title", "value": "x"})
        assert response.status_code == 404

    def it_links_the_homes_start_a_page_list_to_the_upload(client: Client):
        _login(client, "card_home")
        html = client.get(reverse("hub_wiki_home")).content.decode()
        assert '<li><a href="/wiki/upload/">A file or document</a></li>' in html


def describe_the_entry_points():
    def _upload_button(html: str) -> bool:
        return "$dispatch('open-modal', 'wiki-upload')" in html

    def it_puts_upload_beside_new_page_on_the_home(client: Client):
        _login(client, "entry_home")
        html = client.get(reverse("hub_wiki_home")).content.decode()
        assert 'data-guidance-target="wiki.upload">&#8593; Upload A File</button>' in html
        assert 'id="wiki-upload-title">Upload A File</h2>' in html
        assert '<a href="/wiki/new/" class="pl-btn pl-btn--primary">+ New Page</a>' in html

    def it_hides_upload_on_the_home_from_an_inactive_member(client: Client):
        _login(client, "entry_home_inactive", status=Member.Status.INVITED)
        html = client.get(reverse("hub_wiki_home")).content.decode()
        assert not _upload_button(html)
        assert "wiki-upload-title" not in html

    def it_puts_upload_on_a_landing_header_with_the_guild_prefilled(client: Client):
        user = _login(client, "entry_landing")
        guild, other = GuildFactory(), GuildFactory()
        GuildMembershipFactory(guild=guild, member=user.member)
        GuildMembershipFactory(guild=other, member=user.member)
        response = client.get(reverse("hub_wiki_guild", args=[guild.slug]))
        html = response.content.decode()
        assert _upload_button(html)
        assert html.count("$dispatch('open-modal', 'wiki-upload')") == 1
        assert response.context["wiki_upload_form"].initial["guild"] == str(guild.pk)

    def it_hides_upload_on_a_landing_from_an_inactive_member(client: Client):
        _login(client, "entry_landing_inactive", status=Member.Status.INVITED)
        guild = GuildFactory()
        assert not _upload_button(client.get(reverse("hub_wiki_guild", args=[guild.slug])).content.decode())

    def it_puts_upload_in_the_guild_tabs_search_row(client: Client):
        user = _login(client, "entry_tab")
        guild = GuildFactory()
        GuildMembershipFactory(guild=guild, member=user.member)
        WikiPageFactory(guild=guild)
        html = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        row = html.split('class="pl-wp-tab__search-actions"', 1)[1].split("</span>", 1)[0]
        assert "+ Start A Page" in row
        assert _upload_button(row)

    def it_puts_upload_in_the_guild_tabs_empty_state(client: Client):
        user = _login(client, "entry_tab_empty")
        guild = GuildFactory()
        GuildMembershipFactory(guild=guild, member=user.member)
        html = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        empty = html.split('class="pl-wp-tab__empty-actions"', 1)[1].split("</div>", 1)[0]
        assert _upload_button(empty)

    def it_hides_upload_on_the_guild_tab_from_an_inactive_member(client: Client):
        _login(client, "entry_tab_inactive", status=Member.Status.INVITED)
        guild = GuildFactory()
        WikiPageFactory(guild=guild)
        html = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        assert not _upload_button(html)


def describe_the_stored_file():
    def it_stores_the_type_the_extension_names_not_the_one_the_browser_claimed(client: Client):
        from django.core.files.storage import FileSystemStorage

        _login(client, "stored_type")
        handed: list[str] = []
        real_save = FileSystemStorage._save

        def spy(storage, name, content):
            handed.append(content.content_type)
            return real_save(storage, name, content)

        disguised = SimpleUploadedFile("notes.pdf", b"<html><script>x</script>", content_type="text/html")
        with patch.object(FileSystemStorage, "_save", spy):
            _post(client, file=disguised, title="Disguised")
        assert handed == ["application/pdf"]

    def it_falls_back_to_octet_stream_for_a_type_it_cannot_name():
        page = WikiPageFactory()
        attachment = WikiAttachment(
            page=page, label="Odd", file=SimpleUploadedFile("notes.xyzzy", b"x", content_type="text/html")
        )
        captured: list[str] = []
        from django.core.files.storage import FileSystemStorage

        real_save = FileSystemStorage._save

        def spy(storage, name, content):
            captured.append(content.content_type)
            return real_save(storage, name, content)

        with patch.object(FileSystemStorage, "_save", spy):
            attachment.save()
        assert captured == ["application/octet-stream"]

    def it_records_the_size_and_never_asks_storage_for_it(client: Client):
        _login(client, "stored_size")
        _post(client, file=_pdf(size=2048), title="Sized")
        attachment = WikiPage.objects.get(title="Sized").attachments.get()
        assert attachment.size_bytes == len(b"%PDF-1.4 cone chart") + 2048
        page = WikiPage.objects.get(title="Sized")
        with patch.object(type(attachment.file), "size", new_callable=PropertyMock) as size:
            client.get(page.get_absolute_url())
            client.get(reverse("hub_wiki_search"), {"q": "Sized"})
            client.get(reverse("hub_wiki_guild", args=["space-wide"]))
        size.assert_not_called()


def describe_the_upload_form():
    def it_requires_a_guild_when_space_wide_is_not_allowed():
        guild = GuildFactory(name="Only Guild")
        form = WikiUploadForm(scope_guilds=[guild], may_create_space_wide=False)
        assert form.fields["guild"].choices == [(str(guild.pk), "Only Guild")]
        assert form.fields["guild"].required is True


def describe_the_new_page_kind_select():
    def it_never_offers_file_or_document():
        values = [value for value, _label in WikiPageCreateForm().fields["kind"].choices]
        assert WikiPage.Kind.DOCUMENT not in values
        assert WikiPage.Kind.REFERENCE in values
