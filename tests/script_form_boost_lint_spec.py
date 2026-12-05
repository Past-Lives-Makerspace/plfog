"""A form a script submits opts out of hx-boost (#1457).

``hub/base.html`` boosts every form under its body, and htmx's boosted submit listener does not
care that an Alpine ``@submit.prevent`` handler also runs: Submit Content's form went out twice, its
JSON flow and a boosted GET that swapped the page (with the caption in the URL), so the thank-you
state never showed. A form whose ``@submit.prevent`` (or ``x-on:submit.prevent``) handler does the
sending carries ``hx-boost="false"``. A handler that only notes the submit (``@submit="dirty = false"``)
lets the form go and is not this case.
"""

from __future__ import annotations

import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
FORM_TAG = re.compile(r"<form\b[^>]*>", re.S)
SCRIPT_SUBMIT = re.compile(r"(?:@|x-on:)submit(?:\.[a-z]+)*\.prevent\b")


def _offenders(text: str) -> list[str]:
    return [tag for tag in FORM_TAG.findall(text) if SCRIPT_SUBMIT.search(tag) and 'hx-boost="false"' not in tag]


def describe_script_submitted_forms():
    def it_finds_a_script_form_that_would_be_boosted():
        assert _offenders('<form @submit.prevent="submit()" novalidate>') != []
        assert _offenders('<form x-on:submit.prevent="go()">') != []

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
