"""BDD specs for components/modal.html's ``modal_headless`` and ``modal_backdrop_class`` (#1477).

Top bar search draws its whole box in the body, so the title row goes and the title stays as the
dialog's accessible name; the backdrop takes one more class to sit the box near the top.
"""

from __future__ import annotations

from django.template.loader import render_to_string


def describe_modal_headless():
    def it_drops_the_title_row_and_names_the_dialog_by_its_title():
        html = render_to_string(
            "components/modal.html",
            {
                "modal_id": "search",
                "modal_title": "Search",
                "modal_headless": True,
                "modal_backdrop_class": "pl-search-backdrop",
            },
        )
        assert "pl-modal__header" not in html
        assert 'aria-label="Search"' in html
        assert "aria-labelledby" not in html
        assert 'class="pl-modal-backdrop pl-search-backdrop"' in html
        assert "@keydown.escape.window" in html

    def it_keeps_the_title_row_by_default():
        html = render_to_string("components/modal.html", {"modal_id": "plain", "modal_title": "Plain"})
        assert "pl-modal__header" in html
        assert 'aria-labelledby="plain-title"' in html
        assert 'class="pl-modal-backdrop"' in html
