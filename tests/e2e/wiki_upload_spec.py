"""End-to-end: Upload A File on the Member Wiki (#1532).

A member of one guild opens the wiki home, presses Upload A File, picks a small PDF (built here
by hand, since reportlab is not installed), sees the title filled in from the file name and the
guild filled in, uploads, and lands on the new File or document page with the PDF in its frame
and the bar naming the file. Every name here is invented.

``CAPTURE_1532_DIR=<dir>`` also saves the fragment's two guidance shots to the standard frame
(``tests/e2e/guidance.py``): ``step-1.png``, the home with the modal open and Upload A File
ringed, and ``step-2.png``, the PDF page; then the PR pictures: the modal and the page at desktop
(1280) dark and light and at phone (390) dark. Run on PostgreSQL with ``pytest -m e2e``; take the
captures with ``--browser-channel chromium``, because the default headless shell has no PDF viewer
and draws the frame empty.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import Member, WikiPage
from tests.e2e.guidance import shoot
from tests.features import turn_on
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    WikiPageFactory,
)

MEMBER_EMAIL = "wiki-upload-rowan@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1532_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
FILE_NAME = "Cone_Temperature_Chart.pdf"


def _pdf_bytes() -> bytes:
    """A one page PDF with a heading and a few rows of a cone chart, written out by hand."""
    lines = [
        ("F2", 26, 72, 700, "Cone Temperature Chart"),
        ("F1", 13, 72, 660, "Cone 022   586 C    Lustres and overglaze"),
        ("F1", 13, 72, 636, "Cone 06    999 C    Low fire glaze"),
        ("F1", 13, 72, 612, "Cone 04    1060 C   Bisque"),
        ("F1", 13, 72, 588, "Cone 6     1222 C   Mid fire glaze"),
        ("F1", 13, 72, 564, "Cone 10    1285 C   High fire, gas kiln only"),
        ("F1", 11, 72, 520, "Medium heating rate. Hold 10 minutes at peak for glaze firings."),
    ]
    stream = "\n".join(f"BT /{font} {size} Tf {x} {y} Td ({text}) Tj ET" for font, size, x, y, text in lines)
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        " /Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def _theme(page, theme: str) -> None:
    page.evaluate(
        "(t) => t === 'light' ? document.documentElement.setAttribute('data-theme', 'light') : document.documentElement.removeAttribute('data-theme')",
        theme,
    )


def _set_drawer(page, *, is_open: bool) -> None:
    """Open or close the hub sidebar (the body's Alpine ``sidebarOpen``) and let it settle."""
    page.evaluate("(v) => { Alpine.$data(document.body).sidebarOpen = v; }", is_open)
    page.wait_for_timeout(300)


def _save(page, name: str, size: dict[str, int], theme: str, *, full_page: bool) -> None:
    """One PR picture at ``size`` in ``theme``, the sidebar open on the desktop only."""
    page.set_viewport_size(size)
    _set_drawer(page, is_open=size is DESKTOP)
    _theme(page, theme)
    page.wait_for_timeout(700)
    page.screenshot(path=str(Path(CAPTURE_DIR or ".") / f"{name}.png"), full_page=full_page)


def _reset(page) -> None:
    _theme(page, "dark")
    page.set_viewport_size(DESKTOP)
    _set_drawer(page, is_open=True)


def _make_member() -> Member:
    MembershipPlanFactory()  # so the user signal provisions the member
    user = User.objects.create_user(username=MEMBER_EMAIL, email=MEMBER_EMAIL)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Rowan Ashby"
    member.save(update_fields=["status", "full_legal_name"])
    return member


def _seed(member: Member):
    """A ceramics guild the member belongs to, led by someone else, with a few written pages."""
    lead = MemberFactory(full_legal_name="Marisol Quade", preferred_name="")
    guild = GuildFactory(name="Ceramics Guild", guild_lead=lead)
    GuildMembershipFactory(guild=guild, member=member)
    for title, kind, body in (
        ("Skutt KM-1027 Kiln", WikiPage.Kind.MACHINE, "The big electric kiln by the back wall."),
        ("Loading and Firing the Kiln", WikiPage.Kind.HOWTO, "Shelves, posts, and the half inch rule."),
        ("What The Heck Are Cones?", WikiPage.Kind.REFERENCE, "Cones measure heat work, not temperature."),
    ):
        WikiPageFactory(guild=guild, title=title, kind=kind, body=body, created_by=lead)
    return guild


def describe_uploading_a_file_to_the_wiki():
    def it_turns_a_pdf_into_a_page_of_its_own(live_server, page, login_via_code, serve_media):
        turn_on("wiki")
        member = _make_member()
        guild = _seed(member)
        login_via_code(MEMBER_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hub_wiki_home')}")

        page.locator('[data-guidance-target="wiki.upload"]').click()
        modal = page.locator(".pl-modal-backdrop").filter(has_text="Upload A File")
        expect(modal).to_be_visible()
        modal.locator('input[type="file"]').set_input_files(
            {"name": FILE_NAME, "mimeType": "application/pdf", "buffer": _pdf_bytes()}
        )
        # The title comes from the file name, and the member's only guild is already chosen.
        expect(modal.get_by_label("Title")).to_have_value("Cone Temperature Chart")
        expect(modal.get_by_label("Where it belongs")).to_have_value(str(guild.pk))
        expect(modal.locator(".cls-image-upload-label")).to_have_text(FILE_NAME)
        expect(modal.locator("[data-wiki-upload-chip]")).to_have_text("pdf")
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-1.png", target="wiki.upload")
            _save(page, "modal-desktop-dark", DESKTOP, "dark", full_page=False)
            _save(page, "modal-desktop-light", DESKTOP, "light", full_page=False)
            _save(page, "modal-phone-dark", PHONE, "dark", full_page=False)
            _reset(page)

        # The busy lock: record the Upload button's state just after the submit fires, in
        # sessionStorage so it survives the navigation, then read it on the new page.
        page.evaluate(
            """() => document.addEventListener('submit', () => setTimeout(() => {
                const btn = document.querySelector('form[data-wiki-upload-form] button[data-pl-busy]');
                sessionStorage.setItem('uploadBusy', btn.disabled + ' ' + btn.textContent.trim());
            }, 0))"""
        )
        with page.expect_navigation():
            modal.get_by_role("button", name="Upload", exact=True).click()
        wiki_page = WikiPage.objects.get(title="Cone Temperature Chart")
        page.wait_for_url(f"**{wiki_page.get_absolute_url()}")

        assert page.evaluate("() => sessionStorage.getItem('uploadBusy')") == "true Uploading..."
        assert wiki_page.kind == WikiPage.Kind.DOCUMENT
        assert wiki_page.guild == guild
        expect(
            page.get_by_text("Uploaded. Add a line about what it is, if you like.").locator("visible=true")
        ).to_have_count(1)
        bar = page.locator(".pl-wp-doc__bar")
        expect(bar.locator(".pl-wp-filechip")).to_have_text("PDF")
        expect(bar).to_contain_text("uploaded")
        expect(bar).to_contain_text("by Rowan")
        expect(bar.get_by_role("link", name="Open")).to_have_attribute("target", "_blank")
        expect(page.locator("iframe.pl-wp-doc__frame")).to_have_attribute("title", "Cone Temperature Chart")
        expect(page.locator("iframe.pl-wp-doc__frame")).to_be_visible()
        frame = page.locator("iframe.pl-wp-doc__frame")
        assert frame.get_attribute("src") == frame.get_attribute("data-src")
        expect(page.get_by_text("Nobody has said what this file is for yet.")).to_be_visible()
        # The file shows once, as the page, and not again under Files And Photos.
        expect(page.locator(".pl-wp-attach__card")).to_have_count(0)
        if CAPTURE_DIR:
            page.wait_for_timeout(1500)  # the PDF viewer draws its first page
            shoot(page, Path(CAPTURE_DIR) / "step-2.png")
            _save(page, "page-desktop-dark", DESKTOP, "dark", full_page=True)
            _save(page, "page-desktop-light", DESKTOP, "light", full_page=True)
            _save(page, "page-phone-dark", PHONE, "dark", full_page=True)
            _reset(page)

        # On a phone the frame goes (Android draws a PDF iframe blank) and never loads the PDF, the
        # bar's Open stays, and nothing scrolls sideways.
        page.set_viewport_size(PHONE)
        page.reload()
        _set_drawer(page, is_open=False)
        expect(page.locator("iframe.pl-wp-doc__frame")).to_be_hidden()
        assert page.locator("iframe.pl-wp-doc__frame").get_attribute("src") is None
        expect(page.locator(".pl-wp-doc__bar").get_by_role("link", name="Open")).to_be_visible()
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
