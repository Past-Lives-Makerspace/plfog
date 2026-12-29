"""A portal page read as data (#1899): what a browser would show and send, from the HTML alone."""

from __future__ import annotations

from typing import Any

from core.page_data import read_page

ADDRESS = "/guilds/4/edit/?tab=staff"


def _controls(html: str) -> list[dict[str, Any]]:
    return read_page(html, ADDRESS).controls()


def _fields(html: str) -> dict[str, dict[str, Any]]:
    [control] = _controls(html)
    return {field["name"]: field for field in control["fields"]}


def describe_title_and_text():
    def it_reads_the_title_and_one_line_for_each_block():
        page = read_page(
            "<html><head><title>  Edit \n Guild </title><style>p{}</style></head><body><svg><title>Icon</title></svg>"
            "<h1>Weaving &amp; Dyeing</h1><p>Two <b>big</b>\n looms</p><script>var a = 1</script>"
            "<template><p>Unused</p></template><select><option>Hidden choice</option></select></body></html>",
            ADDRESS,
        )

        assert page.title == "Edit Guild"
        assert page.text == "Weaving & Dyeing\nTwo big looms"

    def it_has_no_title_for_a_fragment():
        assert read_page("<p>Saved</p>", ADDRESS).as_data() == {
            "title": "",
            "text": "Saved",
            "links": [],
            "controls": [],
        }

    def it_forgives_unclosed_and_stray_tags():
        assert read_page("</div><ul><li>One<li>Two</ul></p><br/>Three<div/>", ADDRESS).text == "One\nTwo\nThree"

    def it_reads_a_very_deep_page():
        assert read_page("<div>" * 5000 + "Deep", ADDRESS).text == "Deep"


def describe_links():
    def it_joins_addresses_and_drops_repeats_and_dead_ends():
        links = read_page(
            '<a href="?tab=hours">Hours</a><a href="?tab=hours">Hours</a><a href="/tab/" aria-label="My Tab"></a>'
            '<a href="#top">Top</a><a href="javascript:void(0)">Menu</a><a>Nowhere</a>'
            '<a href="https://example.com/x">Out</a>',
            ADDRESS,
        ).links()

        assert links == [
            {"text": "Hours", "address": "/guilds/4/edit/?tab=hours"},
            {"text": "My Tab", "address": "/tab/"},
            {"text": "Out", "address": "https://example.com/x"},
        ]


def describe_a_form():
    def it_posts_to_its_own_page_by_default_and_is_named_by_its_button():
        [control] = _controls('<form method="post"><button type="button">No</button><button>Save</button></form>')

        assert control == {"address": ADDRESS, "method": "POST", "label": "Save", "fields": []}

    def it_takes_its_name_from_aria_label_or_a_submit_input():
        named, by_input, bare = _controls(
            '<form aria-label="Search"></form><form action="/a/"><input type="submit" value="Go"></form><form></form>'
        )

        assert (named["label"], named["method"]) == ("Search", "GET")
        assert (by_input["label"], by_input["address"]) == ("Go", "/a/")
        assert bare["label"] == ""

    def it_does_not_guess_an_address_a_script_sets():
        assert [c["address"] for c in _controls('<form :action="x"></form><form x-bind:action="y"></form>')] == [
            None,
            None,
        ]

    def it_leaves_out_csrf_unnamed_disabled_and_unsent_inputs():
        fields = _fields(
            '<form><input type="hidden" name="csrfmiddlewaretoken" value="secret"><input value="x">'
            '<input name="off" disabled><input type="reset" name="r"><input type="button" name="b">'
            '<input type="hidden" name="form_id" value="profile"></form>'
        )

        assert fields == {
            "form_id": {
                "name": "form_id",
                "label": "",
                "type": "hidden",
                "required": False,
                "choices": None,
                "value": "profile",
            }
        }

    def it_reads_labels_requirements_and_values():
        fields = _fields(
            '<form><label for="n">Full\n name</label><input id="n" name="name" required value="Ada">'
            '<label>Notes <textarea name="notes" aria-required="true">\nLine</textarea></label>'
            '<input name="q" type="search" placeholder="Find"><span id="hint">Rate</span>'
            '<input name="rate" type="number" aria-labelledby="hint"><input name="pw" type="password" value="x">'
            '<input name="photo" type="file"></form>'
        )

        assert [(f["label"], f["type"], f["required"], f["value"]) for f in fields.values()] == [
            ("Full name", "text", True, "Ada"),
            ("Notes", "textarea", True, "Line"),
            ("Find", "search", False, ""),
            ("Rate", "number", False, ""),
            ("", "password", False, None),
            ("", "file", False, None),
        ]

    def it_reads_a_select_with_its_current_value():
        fields = _fields(
            '<form><select name="role"><option value="">Pick<option value="lead" selected>Lead</select>'
            '<select name="day"><option>Mon</option><option>Tue</option></select><select name="none"></select>'
            '<select name="tags" multiple><option selected>a</option><option>b</option><option selected>c</option>'
            "<option disabled>d</option></select></form>"
        )

        assert fields["role"]["choices"] == [{"value": "", "label": "Pick"}, {"value": "lead", "label": "Lead"}]
        assert fields["role"]["value"] == "lead"
        assert fields["day"]["value"] == "Mon"
        assert fields["none"]["value"] is None
        assert (fields["tags"]["type"], fields["tags"]["value"]) == ("select-multiple", ["a", "c"])

    def it_groups_radio_buttons_and_checkboxes():
        fields = _fields(
            '<form><fieldset><legend>Size</legend><label><input type="radio" name="size" value="s" required>Small'
            '</label><label><input type="radio" name="size" value="l" checked>Large</label></fieldset>'
            '<div role="group" aria-label="Days"><input type="checkbox" name="day" value="1" checked>'
            '<input type="checkbox" name="day" value="2" checked><input type="checkbox" name="day" value="3" checked>'
            '</div><label><input type="checkbox" name="agree">I agree</label></form>'
        )

        assert fields["size"] == {
            "name": "size",
            "label": "Size",
            "type": "radio",
            "required": True,
            "choices": [{"value": "s", "label": "Small"}, {"value": "l", "label": "Large"}],
            "value": "l",
        }
        assert (fields["day"]["label"], fields["day"]["value"]) == ("Days", ["1", "2", "3"])
        assert (fields["agree"]["label"], fields["agree"]["value"]) == ("I agree", None)
        assert fields["agree"]["choices"] == [{"value": "on", "label": "I agree"}]

    def it_lists_a_checkbox_outside_any_form_control_group_without_a_label():
        [control] = _controls('<input type="checkbox" name="on" hx-post="/toggle/">')

        assert control["fields"][0]["label"] == ""

    def it_includes_inputs_elsewhere_that_name_the_form_and_buttons_that_send_a_value():
        fields = _fields(
            '<form id="f" action="/save/"><input name="mine"><input name="other" form="g">'
            '<button name="do" value="approve" formaction="/approve/">Approve</button></form><input name="far" form="f">'
        )

        assert list(fields) == ["mine", "do", "far"]
        assert (fields["do"]["value"], fields["do"]["label"]) == ("approve", "Approve")
        assert fields["do"]["address"] == "/approve/"

    def it_reads_a_form_in_a_template_only_when_a_script_draws_it():
        controls = _controls(
            '<template x-if="open"><form action="/live/"></form></template><template><form action="/dead/"></form>'
            "</template>"
        )

        assert [control["address"] for control in controls] == ["/live/"]


def describe_an_htmx_control():
    def it_sends_the_inherited_values_and_what_it_includes():
        [control] = _controls(
            '<div hx-vals=\'{"week": 2, "csrfmiddlewaretoken": "secret"}\'><button hx-post="/start/" title="Start"'
            ' hx-vals=\'{"day": "mon"}\' hx-include="#code, [name=seats], closest section, .other, #gone"></button>'
            '</div><input id="code" name="code" value="A1"><input name="seats" value="3">'
        )

        assert (control["address"], control["method"], control["label"]) == ("/start/", "POST", "Start")
        assert [(f["name"], f["value"]) for f in control["fields"]] == [
            ("code", "A1"),
            ("seats", "3"),
            ("week", 2),
            ("day", "mon"),
        ]

    def it_sends_its_own_value_and_its_forms_fields_unless_it_reads():
        form, check, save = _controls(
            '<form action="/f/"><input name="email" hx-get="/check/" value="a@example.com">'
            '<input name="seats" value="1"><button hx-patch="/save/">Save</button></form>'
        )

        assert [f["name"] for f in form["fields"]] == ["email", "seats"]
        assert (check["method"], [f["name"] for f in check["fields"]]) == ("GET", ["email"])
        assert (save["method"], [f["name"] for f in save["fields"]]) == ("PATCH", ["email", "seats"])

    def it_is_one_control_when_a_form_says_the_same_both_ways():
        same = '<form action="/f/" method="post" hx-post="/f/"><input name="a"></form>'
        only_htmx = '<form hx-post="/g/"><input name="a"><button>Send</button></form>'

        assert [(c["address"], c["method"]) for c in _controls(same + only_htmx)] == [("/f/", "POST"), ("/g/", "POST")]

    def it_skips_values_only_a_browser_can_work_out():
        [scripted, listed, this] = _controls(
            "<button hx-get=\"/a/\" hx-vals='js:{h: 1}'>A</button><button hx-get=\"/b/\" hx-vals='[1]'>B</button>"
            '<form hx-get="/c/" hx-include="this"><input name="x"></form>'
        )

        assert scripted["fields"] == listed["fields"] == []
        assert [f["name"] for f in this["fields"]] == ["x"]


def describe_error_texts():
    def it_reads_error_elements_once_and_skips_ones_a_script_hides():
        page = read_page(
            '<ul class="errorlist"><li>Pick a day.</li></ul><p class="pl-field-error">Pick a day.</p>'
            '<p class="reg-error-block">Sold out.</p><p class="error-free">Fine</p>'
            '<p class="pl-tours__error">Full.</p><p class="hub-form-error"></p>'
            '<p class="pl-field-error" x-show="tooBig">Too big.</p><div x-cloak><p class="pl-form-errors">No</p></div>',
            ADDRESS,
        )

        assert page.error_texts() == ["Pick a day.", "Sold out.", "Full."]
