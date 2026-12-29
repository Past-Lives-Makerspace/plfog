"""A rendered portal page read as data, for a request signed by an API token (#1899).

:func:`read_page` gives the page's title, readable text, links and controls. A control is one thing a
person can submit: a form, a button that posts somewhere of its own (``formaction``), or an element
with an ``hx-get`` / ``hx-post`` and siblings. Each says its address, its method and its fields as the
browser would send them. CSRF tokens are left out: a token request needs none, and an answer should
carry no credential.

What a script decides in the browser cannot be read from HTML. An address bound by Alpine
(``:action``) is None rather than a guess, and ``hx-vals='js:...'`` is skipped.

Standard library only: ``html.parser`` feeds a small tree, which is walked without recursion so a
deeply nested page cannot exhaust the stack.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
#: Never read as page text: code, drawings and what the head holds.
SILENT_TAGS = frozenset({"script", "style", "svg", "noscript", "head"})
#: Read as fields, so their contents are not repeated in the page text.
FIELD_TAGS = frozenset({"select", "textarea"})
#: Tags that stay on the line of text around them; every other one starts a new line.
INLINE_TAGS = frozenset(
    {"a", "abbr", "b", "code", "em", "i", "label", "mark", "q", "s", "small", "span", "strong", "sub", "sup", "time"}
    | {"u", "button", "input", "img", "wbr"}
)
#: A tag whose end may be left out closes when one of the same kind opens.
SELF_ENDING_TAGS = frozenset({"option", "li"})
#: Inputs that send nothing of their own.
UNSENT_INPUT_TYPES = frozenset({"button", "reset", "image"})
HTMX_METHODS = ("get", "post", "put", "patch", "delete")
CSRF_FIELD = "csrfmiddlewaretoken"
#: Attributes that make a ``<template>`` part of the live page (Alpine renders it).
LIVE_TEMPLATE_ATTRS = ("x-if", "x-for", "x-teleport")
#: Attributes of an element that a script may be hiding.
HIDDEN_ATTRS = ("hidden", "x-show", "x-cloak", "x-if", "x-text")

_CLOSEST_RE = re.compile(r"closest\s+([a-z]+)")
_NAME_SELECTOR_RE = re.compile(r"\[name=['\"]?([^'\"\]]+)['\"]?\]")
_ERROR_CLASS_RE = re.compile(r"(?:^|[-_])(?:errors?(?:-block)?|errorlist)$")


@dataclass(eq=False)
class Node:
    """One element of the page, or a run of text (``tag`` is ``""``)."""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    text: str = ""
    parent: Node | None = None
    children: list[Node] = field(default_factory=list)

    def walk(self) -> Iterator[Node]:
        """This node and everything inside it, in page order, skipping templates nothing renders."""
        waiting = [self]
        while waiting:
            node = waiting.pop()
            yield node
            waiting.extend(child for child in reversed(node.children) if not child.is_inert_template)

    def ancestors(self) -> Iterator[Node]:
        """The elements around this one, nearest first."""
        node = self.parent
        while node is not None:
            yield node
            node = node.parent

    def closest(self, tag: str) -> Node | None:
        """This node or the nearest one around it with ``tag``."""
        return next((node for node in (self, *self.ancestors()) if node.tag == tag), None)

    @property
    def is_inert_template(self) -> bool:
        return self.tag == "template" and not any(name in self.attrs for name in LIVE_TEMPLATE_ATTRS)


class _TreeBuilder(HTMLParser):
    """Feeds a page into :class:`Node` objects, forgiving unclosed and stray end tags as a browser does."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#page")
        self._open = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in SELF_ENDING_TAGS and self._open.tag == tag:
            self._open = self._parent_of(self._open)
        # The first of a repeated attribute wins, as in a browser.
        node = Node(tag, {name: value or "" for name, value in reversed(attrs)}, parent=self._open)
        self._open.children.append(node)
        if tag not in VOID_TAGS:
            self._open = node

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        node = self._open.closest(tag)
        if node is not None:
            self._open = self._parent_of(node)

    def handle_data(self, data: str) -> None:
        self._open.children.append(Node("", text=data, parent=self._open))

    def _parent_of(self, node: Node) -> Node:
        return node.parent or self.root


class Page:
    """One parsed page and the address it was read at."""

    def __init__(self, html: str, address: str) -> None:
        builder = _TreeBuilder()
        builder.feed(html)
        builder.close()
        self.address = address
        self.nodes = list(builder.root.walk())
        self._root = builder.root
        self._by_id = {node.attrs["id"]: node for node in reversed(self.nodes) if node.attrs.get("id")}
        self._labels = {node.attrs["for"]: node for node in self.nodes if node.tag == "label" and "for" in node.attrs}

    @property
    def title(self) -> str:
        """The page's ``<title>``; ``""`` for a fragment."""
        titles = (n for n in self.nodes if n.tag == "title" and n.closest("svg") is None)
        return " ".join("".join(child.text for child in next(titles, Node("")).children).split())

    @property
    def text(self) -> str:
        """The readable text, one line for each block."""
        return _text_of(self._root)

    def error_texts(self) -> list[str]:
        """What the page's own error elements say (``pl-field-error``, ``reg-error-block``, ``errorlist``), without hidden ones."""
        found: list[str] = []
        for node in self.nodes:
            if not any(_ERROR_CLASS_RE.search(name) for name in node.attrs.get("class", "").split()):
                continue
            if any(name in around.attrs for around in (node, *node.ancestors()) for name in HIDDEN_ATTRS):
                continue
            text = " ".join(_text_of(node).split())
            if text and text not in found:
                found.append(text)
        return found

    def links(self) -> list[dict[str, str]]:
        """Every link with somewhere to go, once each."""
        found: list[dict[str, str]] = []
        for node in self.nodes:
            href = node.attrs.get("href", "")
            if node.tag != "a" or not href or href.startswith(("#", "javascript:")):
                continue
            link = {"text": self._name_of(node), "address": self._join(href)}
            if link not in found:
                found.append(link)
        return found

    def controls(self) -> list[dict[str, Any]]:
        """Every form and HTMX control, in page order."""
        found: list[dict[str, Any]] = []
        for node in self.nodes:
            htmx = next((method for method in HTMX_METHODS if f"hx-{method}" in node.attrs), None)
            if node.tag == "form" and (htmx is None or "action" in node.attrs):
                found.append(self._form(node))
            if htmx is not None:
                control = self._htmx(node, htmx)
                if control not in found:
                    found.append(control)
        return found

    def as_data(self) -> dict[str, Any]:
        """The page as the JSON answer carries it."""
        return {"title": self.title, "text": self.text, "links": self.links(), "controls": self.controls()}

    # --- Controls ---

    def _form(self, form: Node) -> dict[str, Any]:
        bound = ":action" in form.attrs or "x-bind:action" in form.attrs
        return {
            "address": None if bound else self._join(form.attrs.get("action", "")),
            "method": (form.attrs.get("method") or "get").upper(),
            "label": self._label_of_form(form),
            "fields": self._fields(self._controls_in(form)),
        }

    def _htmx(self, node: Node, method: str) -> dict[str, Any]:
        """An element htmx sends: its own value, what ``hx-include`` names, its form's fields and ``hx-vals``."""
        form = node.closest("form")
        sent = self._controls_in(form) if form is not None and (node is form or method != "get") else []
        if node.attrs.get("name"):
            sent = [node, *sent]
        sent = [*sent, *self._included(node)]
        fields = self._fields(list(dict.fromkeys(sent)))
        for name, value in self._extra_values(node).items():
            if name != CSRF_FIELD:
                fields.append(_field(name, "", "hidden", value=value))
        return {
            "address": self._join(node.attrs[f"hx-{method}"]),
            "method": method.upper(),
            "label": self._label_of_form(node) if node is form else self._name_of(node),
            "fields": fields,
        }

    def _included(self, node: Node) -> list[Node]:
        """The fields the nearest ``hx-include`` names: ``#id``, ``[name=x]``, ``this`` and ``closest <tag>``."""
        holder = next((n for n in (node, *node.ancestors()) if "hx-include" in n.attrs), None)
        if holder is None:
            return []
        included: list[Node] = []
        for selector in holder.attrs["hx-include"].split(","):
            selector = selector.strip()
            by_name = _NAME_SELECTOR_RE.fullmatch(selector)
            closest = _CLOSEST_RE.fullmatch(selector)
            if by_name:
                included += [n for n in self.nodes if _is_field(n) and n.attrs["name"] == by_name[1]]
                continue
            target = holder.closest(closest[1]) if closest else holder if selector == "this" else None
            if selector.startswith("#"):
                target = self._by_id.get(selector[1:])
            if target is not None:
                included += self._controls_in(target)
        return included

    @staticmethod
    def _extra_values(node: Node) -> dict[str, Any]:
        """``hx-vals`` of the element and, as htmx inherits them, of those around it."""
        values: dict[str, Any] = {}
        for holder in (*reversed(list(node.ancestors())), node):
            try:
                extra = json.loads(holder.attrs.get("hx-vals", "{}"))
            except ValueError:  # "js:{...}": only a browser can say.
                continue
            if isinstance(extra, dict):
                values |= extra
        return values

    # --- Fields ---

    def _controls_in(self, holder: Node) -> list[Node]:
        """The named inputs of ``holder``; for a form, also those elsewhere that name it with ``form="id"``."""
        form_id = holder.attrs.get("id") if holder.tag == "form" else None
        inside = [n for n in holder.walk() if _is_field(n) and (holder.tag != "form" or "form" not in n.attrs)]
        outside = [n for n in self.nodes if form_id and _is_field(n) and n.attrs.get("form") == form_id]
        return [*inside, *outside]

    def _fields(self, nodes: list[Node]) -> list[dict[str, Any]]:
        """One entry for each field. Radio buttons and checkboxes that share a name are one field with choices."""
        fields: list[dict[str, Any]] = []
        groups: dict[str, dict[str, Any]] = {}
        for node in nodes:
            name = node.attrs["name"]
            kind = _type_of(node)
            if kind not in ("radio", "checkbox"):
                fields.append(self._single(node, name, kind))
                continue
            group = groups.get(name)
            if group is None:
                group = groups[name] = _field(name, self._group_label(node), kind, choices=[])
                fields.append(group)
            self._add_choice(group, node)
        for group in groups.values():
            if group["type"] == "checkbox" and len(group["choices"]) == 1:
                group["label"] = group["choices"][0]["label"] or group["label"]
        return fields

    def _add_choice(self, group: dict[str, Any], node: Node) -> None:
        """Add one radio button or checkbox to its field; ``value`` is what is ticked now."""
        value = node.attrs.get("value", "on")
        group["choices"].append({"value": value, "label": self._name_of(node)})
        group["required"] = group["required"] or _is_required(node)
        if "checked" not in node.attrs:
            return
        if group["value"] is None:
            group["value"] = value
        else:
            ticked = group["value"] if isinstance(group["value"], list) else [group["value"]]
            group["value"] = [*ticked, value]

    def _single(self, node: Node, name: str, kind: str) -> dict[str, Any]:
        entry = _field(name, self._name_of(node), kind, required=_is_required(node))
        if node.tag == "select":
            options = [n for n in node.walk() if n.tag == "option" and "disabled" not in n.attrs]
            entry["choices"] = [{"value": _option_value(o), "label": _option_label(o)} for o in options]
            chosen = [_option_value(o) for o in options if "selected" in o.attrs]
            if kind == "select-multiple":
                entry["value"] = chosen
            else:
                # A browser starts on the first choice when none is marked, and on the last of several marked.
                chosen = chosen or [_option_value(o) for o in options[:1]]
                entry["value"] = chosen[-1] if chosen else None
        elif node.tag == "textarea":
            entry["value"] = "".join(child.text for child in node.children).removeprefix("\n")
        elif kind not in ("password", "file"):
            entry["value"] = node.attrs.get("value", "")
        if "formaction" in node.attrs:
            entry["address"] = self._join(node.attrs["formaction"])
        return entry

    # --- Names ---

    def _name_of(self, node: Node) -> str:
        """What a person would call this element: its label, its own words, or its hints."""
        label = self._labels.get(node.attrs.get("id", "")) or (node.closest("label") if _is_field(node) else None)
        own = "" if node.tag in FIELD_TAGS else _text_of(node)
        described = self._by_id.get(node.attrs.get("aria-labelledby", ""))
        words = (
            _text_of(label) if label is not None else "",
            node.attrs.get("aria-label", ""),
            _text_of(described) if described is not None else "",
            own,
            node.attrs.get("title", ""),
            node.attrs.get("placeholder", ""),
        )
        return next((" ".join(text.split()) for text in words if text.strip()), "")

    def _group_label(self, node: Node) -> str:
        """The legend or accessible name of the group a radio button or checkbox sits in."""
        for around in node.ancestors():
            if around.tag == "form":
                break
            legend = next((child for child in around.children if child.tag == "legend"), None)
            if legend is not None:
                return " ".join(_text_of(legend).split())
            if around.attrs.get("role") in ("group", "radiogroup"):
                return self._name_of(Node("", {k: v for k, v in around.attrs.items() if k.startswith("aria-")}))
        return ""

    def _label_of_form(self, form: Node) -> str:
        """A form is named by its accessible name, else by the button that sends it."""
        if form.attrs.get("aria-label"):
            return form.attrs["aria-label"]
        senders = (
            n
            for n in form.walk()
            if (n.tag == "button" and n.attrs.get("type", "submit") == "submit")
            or (n.tag == "input" and n.attrs.get("type") == "submit")
        )
        sender = next(senders, None)
        return "" if sender is None else self._name_of(sender) or sender.attrs.get("value", "")

    def _join(self, address: str) -> str:
        return urljoin(self.address, address.strip())


def read_page(html: str, address: str) -> Page:
    """Parse ``html`` as served at ``address`` (path and query), which its relative addresses join to."""
    return Page(html, address)


def _field(
    name: str,
    label: str,
    kind: str,
    *,
    required: bool = False,
    choices: list[dict[str, str]] | None = None,
    value: Any = None,
) -> dict[str, Any]:
    return {"name": name, "label": label, "type": kind, "required": required, "choices": choices, "value": value}


def _is_field(node: Node) -> bool:
    """Whether a browser would send this element with its form (a CSRF token is never listed)."""
    if node.tag not in ("input", "select", "textarea", "button"):
        return False
    name = node.attrs.get("name", "")
    return (
        bool(name) and name != CSRF_FIELD and "disabled" not in node.attrs and _type_of(node) not in UNSENT_INPUT_TYPES
    )


def _type_of(node: Node) -> str:
    if node.tag == "select":
        return "select-multiple" if "multiple" in node.attrs else "select"
    if node.tag == "textarea":
        return "textarea"
    return (node.attrs.get("type") or ("submit" if node.tag == "button" else "text")).lower()


def _is_required(node: Node) -> bool:
    return "required" in node.attrs or node.attrs.get("aria-required") == "true"


def _option_label(option: Node) -> str:
    return " ".join("".join(child.text for child in option.children).split())


def _option_value(option: Node) -> str:
    return option.attrs.get("value", _option_label(option))


def _text_of(top: Node) -> str:
    """The words inside ``top``, blocks on their own lines, without code, drawings and field contents."""
    pieces: list[str] = []
    waiting: list[Node | str] = [top]
    while waiting:
        node = waiting.pop()
        if isinstance(node, str):
            pieces.append(node)
            continue
        if not node.tag:
            pieces.append(re.sub(r"\s+", " ", node.text))
            continue
        if node is not top and (node.tag in SILENT_TAGS or node.tag in FIELD_TAGS or node.is_inert_template):
            continue
        edge = "" if node.tag in INLINE_TAGS else "\n"
        pieces.append(edge)
        waiting.append(edge)
        waiting.extend(reversed(node.children))
    lines = (" ".join(line.split()) for line in "".join(pieces).split("\n"))
    return "\n".join(line for line in lines if line)
