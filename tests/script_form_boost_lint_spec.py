"""A form a script submits opts out of hx-boost (#1457).

``hub/base.html`` boosts every form under its body, and htmx's boosted submit listener does not
care that an Alpine ``@submit.prevent`` handler also runs: Submit Content's form went out twice, its
JSON flow and a boosted GET that swapped the page (with the caption in the URL), so the thank-you
state never showed. A form whose ``@submit.prevent`` (or ``x-on:submit.prevent``) handler does the
sending carries ``hx-boost="false"``. A handler that only notes the submit (``@submit="dirty = false"``)
lets the form go and is not this case.

The same holds for a form whose ``action`` a script sets before sending it: boost does not follow
the new action. The Content Calendar's drag-to-move form set ``form.action`` on each drop, and every
drop went out as a boosted request to the calendar page itself, so a dragged post never moved
(#1457). A form a script only sends, its action fixed in the markup, boosts correctly and is not
this case (the class composer's is one).
"""

from __future__ import annotations

import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
FORM_TAG = re.compile(r"<form\b[^>]*>", re.S)
SCRIPT_SUBMIT = re.compile(r"(?:@|x-on:)submit(?:\.[a-z]+)*\.prevent\b")


FORM_ID = re.compile(r'\bid="([^"]+)"')


ACTION_SET = re.compile(r"\.action\s*=(?!=)")


def _sent_by_script(tag: str, text: str) -> bool:
    """A handler on the tag sends it, or a script finds it by id and points its action somewhere new."""
    if SCRIPT_SUBMIT.search(tag):
        return True
    form_id = FORM_ID.search(tag)
    return (
        bool(form_id)
        and bool(ACTION_SET.search(text))
        and bool(re.search(r"getElementById\(\s*['\"]" + re.escape(form_id.group(1)) + r"['\"]\s*\)", text))
    )


def _offenders(text: str) -> list[str]:
    return [tag for tag in FORM_TAG.findall(text) if _sent_by_script(tag, text) and 'hx-boost="false"' not in tag]


def describe_script_submitted_forms():
    def it_finds_a_script_form_that_would_be_boosted():
        assert _offenders('<form @submit.prevent="submit()" novalidate>') != []
        assert _offenders('<form x-on:submit.prevent="go()">') != []

    def it_finds_a_form_whose_action_a_script_sets():
        page = (
            '<form method="post" id="move" hidden></form>'
            "<div @drop=\"const f = document.getElementById('move'); f.action = url; f.requestSubmit()\">"
        )
        assert _offenders(page) != []
        assert _offenders(page.replace("hidden>", 'hidden hx-boost="false">')) == []

    def it_leaves_a_form_a_script_only_sends_alone():
        page = '<form method="post" id="go" action="/x/"></form><p @click="document.getElementById(\'go\').requestSubmit()">'
        assert _offenders(page) == []

    def it_leaves_an_opted_out_or_plain_form_alone():
        assert _offenders('<form @submit.prevent="submit()" hx-boost="false">') == []
        assert _offenders('<form method="post" action="/x/">') == []
        assert _offenders('<form method="post" @submit="dirty.tours = false">') == []

    def it_holds_every_template():
        found = {
            str(path.relative_to(TEMPLATES)): tags
            for path in TEMPLATES.rglob("*.html")
            if (tags := _offenders(path.read_text()))
        }
        assert found == {}
