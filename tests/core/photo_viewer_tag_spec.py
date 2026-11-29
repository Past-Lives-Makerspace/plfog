"""``{% photo_viewer %}``: the attributes that open the shared photo viewer (#1364)."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from django.template import Context, Template

from core.templatetags.photo_viewer import photo_viewer


def _photo(url: str) -> SimpleNamespace:
    return SimpleNamespace(image=SimpleNamespace(url=url))


def _attrs(html: str) -> tuple[list[str], int]:
    """The URLs and start index a rendered trigger carries, read back as the viewer reads them."""
    urls = re.search(r'data-photo-viewer="([^"]*)"', html)
    index = re.search(r'data-photo-index="(\d+)"', html)
    assert urls and index
    return json.loads(urls.group(1).replace("&quot;", '"')), int(index.group(1))


def describe_photo_viewer():
    def it_lists_every_photo_full_size_in_order_and_opens_on_the_one_given():
        photos = [_photo("/m/a.jpg"), _photo("/m/b.jpg"), _photo("/m/c.jpg")]

        assert _attrs(photo_viewer(photos, photos[1])) == (["/m/a.jpg", "/m/b.jpg", "/m/c.jpg"], 1)
        assert _attrs(photo_viewer(photos, 2)) == (["/m/a.jpg", "/m/b.jpg", "/m/c.jpg"], 2)

    def it_takes_one_url_and_opens_on_the_first_without_a_start():
        assert _attrs(photo_viewer("/m/plan.png")) == (["/m/plan.png"], 0)
        assert _attrs(photo_viewer([_photo("/m/a.jpg")], None)) == (["/m/a.jpg"], 0)

    def it_wires_the_click_to_the_viewer_and_escapes_the_urls():
        html = photo_viewer(['/m/a"b.jpg'])

        assert "@click.prevent=\"$dispatch('pl-photo-viewer')\"" in html
        assert '"/m/a"b.jpg"' not in html and _attrs(html) == (['/m/a"b.jpg'], 0)

    def it_refuses_a_start_that_is_not_in_the_set():
        with pytest.raises(ValueError):
            photo_viewer([_photo("/m/a.jpg")], _photo("/m/z.jpg"))

    def it_renders_from_a_template_and_into_a_variable():
        html = Template(
            "{% load photo_viewer %}<b {% photo_viewer url %}></b>{% photo_viewer url as v %}<i {{ v }}></i>"
        ).render(Context({"url": "/m/a.jpg"}))

        assert html.count('data-photo-viewer="[&quot;/m/a.jpg&quot;]"') == 2


def describe_the_floor_plan():
    def it_opens_the_plan_in_the_shared_photo_viewer():
        from django.template.loader import render_to_string

        page = SimpleNamespace(floorplan_image=SimpleNamespace(url="/m/plan.png"), floorplan_caption="")

        html = render_to_string("hub/_org_floorplan.html", {"page": page})

        assert _attrs(html) == (["/m/plan.png"], 0) and "pl-guild-lightbox" not in html
