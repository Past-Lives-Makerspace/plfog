"""Members never read "community event" or "Community Calendar" (#512 part 6).

The wording was taken out of labels five times and kept coming back through the one place nobody looked
(a notification subject, then the bell's stored title). This walks every place a member reads it: every
notification's copy on every channel, every registry label and description, every guidance title, and
the rendered text of every template. Comments and template tags are not rendered, so they are skipped.
"""

from __future__ import annotations

import re
from pathlib import Path

from core.events.copy import _CURATED, event_copy
from core.events.registry import Channel, all_events
from core.guidance import GUIDANCE

RETIRED = re.compile(r"community (event|calendar)", re.IGNORECASE)
TEMPLATES = Path(__file__).resolve().parents[3] / "templates"
NOT_RENDERED = (
    re.compile(r"\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}", re.DOTALL),
    re.compile(r"\{#.*?#\}", re.DOTALL),
    re.compile(r"<!--.*?-->", re.DOTALL),
    re.compile(r"\{%.*?%\}", re.DOTALL),
    re.compile(r"\{\{.*?\}\}", re.DOTALL),
)


def _copy_texts() -> list[tuple[str, str]]:
    texts = []
    for key, copy in _CURATED.items():
        for channel, channel_copy in copy.channels.items():
            for text in (channel_copy.subject, channel_copy.body_text, channel_copy.body_html):
                texts.append((f"{key} {channel}", text))
    for event in all_events():
        for channel in Channel:
            channel_copy = event_copy(event.key).copy_for(channel)
            for text in (channel_copy.subject, channel_copy.body_text, channel_copy.body_html):
                texts.append((f"{event.key} {channel.value}", text))
        texts.append((f"{event.key} label", event.label))
        texts.append((f"{event.key} description", event.description))
    texts.extend((f"guidance {item.key}", item.title) for item in GUIDANCE.values())
    return texts


def _rendered_text(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    for pattern in NOT_RENDERED:
        text = pattern.sub(" ", text)
    return text


def describe_member_wording():
    def it_never_says_community_event_to_a_member():
        offenders = [f"{where}: {text!r}" for where, text in _copy_texts() if RETIRED.search(text or "")]
        assert not offenders, "member facing copy names a community event or calendar:\n  " + "\n  ".join(offenders)

    def it_never_says_community_event_on_a_page():
        offenders = [
            f"{path.relative_to(TEMPLATES)}: {match.group(0)!r}"
            for path in sorted(TEMPLATES.rglob("*.html"))
            for match in RETIRED.finditer(_rendered_text(path))
        ]
        assert not offenders, "a template renders a community event or calendar:\n  " + "\n  ".join(offenders)

    def it_would_catch_the_phrase_in_any_case():
        assert RETIRED.search("New Community Event: Potluck")
        assert RETIRED.search("the community calendar")
        assert not RETIRED.search("Join the Community")
