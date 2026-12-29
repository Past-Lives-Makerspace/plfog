"""The names a portal view reads from a request, found in its source and never by running it (#1899).

:class:`FieldReader` follows the request through a view: into its decorators, the helpers it is passed
to, and the form classes that are given ``request.POST``. It reads the code as a tree (``ast``) and
keeps, for each local name, what is known about it (an :data:`Atom`). Names are looked up in the
modules already loaded; no view, helper or form of ours is ever called.

It is best effort and says so. :attr:`ViewCode.fields_complete` means the code reads no name that is
not listed. It is false wherever the submitted data goes somewhere it cannot follow: a formset, a
loop over whatever was sent, a name made of a row's id, a form class picked at run time. A listed
name is one the code reads on some path, so a form may not offer it to everyone. Nothing is guessed.
"""

from __future__ import annotations

import ast
import builtins
import importlib
import inspect
import json
import types
import typing
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from django.conf import settings
from django.db.models.enums import ChoicesType
from django.forms import BaseForm, BaseFormSet, ClearableFileInput, Field, FileField, MultiWidget, SelectDateWidget
from django.views.generic import View
from django.views.generic.edit import FormMixin

#: Where a value came from. ``form``, ``file``, ``query`` and ``json`` are also what a field reports as ``in``.
REQUEST, FORM, FILE, QUERY, JSON, BODY = "request", "form", "file", "query", "json", "body"
REQUEST_PARTS = {"POST": FORM, "FILES": FILE, "GET": QUERY, "body": BODY}
#: Request attributes that read what was sent without a name.
REQUEST_STREAMS = frozenset({"read", "readline", "readlines", "_post", "_files"})

READS_ONE = frozenset({"get", "getlist", "pop", "setdefault", "__contains__"})
COPIES = frozenset({"copy", "dict"})
#: What does not read a name: a query string sent on, or a copy that is written to.
READS_NONE = frozenset({"urlencode", "update", "setlist", "setlistdefault", "appendlist"})
#: How a form gains fields other than by ``self.fields["name"] = ...``. Dropping one hides no name.
ADDS_FIELDS = frozenset({"update", "setdefault"})
HARMLESS_BUILTINS = (bool, len, isinstance, callable, hasattr, id, type)
#: Code outside the repository that takes the request to draw a page, leave a message or sign out, and reads no name.
TRUSTED_MODULES = (
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.messages",
    "django.shortcuts",
    "django.views.static",
    "unfold.sites",
)
#: Widgets that read several names of their own making.
SPLIT_WIDGETS = (MultiWidget, SelectDateWidget)
FUNCTION = types.FunctionType
#: More values than this for one name is a computed name, not a list of them.
MOST_VALUES = 60

Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


@dataclass(frozen=True)
class Sent:
    """Something the request carried, by where."""

    where: str


@dataclass(frozen=True, eq=False)
class Known:
    """A Python object the code names: a constant, a class, a function, a module."""

    value: Any

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Known) and (
            self.value == other.value if isinstance(self.value, str) else self.value is other.value
        )

    def __hash__(self) -> int:
        return hash(self.value) if isinstance(self.value, str) else id(self.value)


@dataclass(frozen=True)
class Made:
    """An instance of ``cls``.

    For a form, the prefix of its field names (None when not known) and where its data was sent, which
    is ``""`` for a form that is only drawn.
    """

    cls: type
    prefix: str | None = ""
    where: str = ""

    def html_name(self, name: str) -> str:
        """The name ``name`` is sent under."""
        return f"{self.prefix}-{name}" if self.prefix else name


@dataclass(frozen=True)
class Bound:
    """A method and the instance it is read from."""

    function: types.FunctionType
    owner: Made


@dataclass(frozen=True)
class FormFields:
    """``form.fields``."""

    owner: Made


@dataclass(frozen=True)
class Parent:
    """``super()`` in a method of ``cls``, for ``owner``."""

    cls: type
    owner: Made


@dataclass(frozen=True)
class Mark:
    """A value known only by its role: see the constants below."""

    role: str


Atom = Sent | Known | Made | Bound | FormFields | Parent | Mark
Value = frozenset[Atom]

UNKNOWN = Mark("unknown")
#: ``request.method``.
METHOD = Mark("method")
#: The ``*args`` or ``**kwargs`` a form is built with: its data and files are in there.
FORM_ARGUMENTS = Mark("form arguments")
#: A function written inside the view, which was already read in place with the view's own names.
INNER = Mark("inner function")

NOTHING: Value = frozenset({UNKNOWN})


def _known(value: Any) -> Value:
    return frozenset({Known(value)})


def _sent(where: str) -> Value:
    return frozenset({Sent(where)})


def _is_tracked(value: Value) -> bool:
    """Whether losing sight of this value could hide a name."""
    return any(isinstance(atom, Sent) or atom is FORM_ARGUMENTS for atom in value)


def _texts(value: Value) -> set[str] | None:
    """The strings ``value`` can be; None when it can be something the code does not show."""
    texts = {atom.value for atom in value if isinstance(atom, Known) and isinstance(atom.value, str)}
    return {str(text) for text in texts} if len(texts) == len(value) else None


@dataclass
class ViewCode:
    """What a view's code shows: its fields as ``(name, where)``, and the methods it tests for."""

    fields: set[tuple[str, str]] = field(default_factory=set)
    methods: set[str] = field(default_factory=set)
    fields_complete: bool = True
    #: Whether a form picks the prefix of its own field names while it is built.
    picks_prefix: bool = False
    returns: Value = frozenset()

    def add(self, other: ViewCode) -> None:
        self.fields |= other.fields
        self.methods |= other.methods
        self.fields_complete = self.fields_complete and other.fields_complete
        self.picks_prefix = self.picks_prefix or other.picks_prefix


@dataclass
class Arguments:
    """A call's arguments, evaluated. ``is_open``: a ``*`` or ``**`` may carry more."""

    positional: list[Value] = field(default_factory=list)
    named: dict[str, Value] = field(default_factory=dict)
    is_open: bool = False
    #: Whether a form hands on the ``*args`` or ``**kwargs`` it is built with.
    has_form_arguments: bool = False

    def tracked(self) -> Value:
        """Every atom of the request among them."""
        values = [*self.positional, *self.named.values()]
        return frozenset(atom for value in values if _is_tracked(value) for atom in value if isinstance(atom, Sent))

    def has_form(self) -> bool:
        """Whether a form that was given data, or its fields, is among them."""
        atoms = [atom for value in (*self.positional, *self.named.values()) for atom in value]
        owners = [atom.owner if isinstance(atom, FormFields) else atom for atom in atoms]
        return any(isinstance(owner, Made) and owner.where != "" for owner in owners)


class FieldReader:
    """Reads views. One reader is made for a whole list, so a shared helper or form is read once."""

    def __init__(self) -> None:
        self._functions: dict[str, dict[tuple[str, int], Definition]] = {}
        self._read: dict[Any, ViewCode] = {}
        self._open: list[Any] = []
        #: The outermost open call that a repeated call led back to, as an index into ``_open``.
        self._loops_to: int | None = None

    def read(self, callback: Callable[..., Any]) -> ViewCode:
        """What the code of a URL pattern's callback shows."""
        view_class = getattr(callback, "view_class", None)
        if view_class is not None:
            return self._class_view(view_class)
        return self.call(callback, Arguments([_sent(REQUEST)], is_open=True))

    def call(self, function: Any, arguments: Arguments, owner: Made | None = None) -> ViewCode:
        """What ``function``'s code shows when it is called with ``arguments``. It is not called."""
        code = _our_function(function)
        if code is None:
            return self._outside(function, arguments)
        node = self._definition(code)
        if node is None:  # Two lambdas on one line.
            return ViewCode(fields_complete=not arguments.tracked())
        names, fits = _bind(code, node, arguments, owner)
        key = (code, frozenset(names.items()))
        if key in self._read:
            return self._read[key]
        if key in self._open:
            index = self._open.index(key)
            self._loops_to = index if self._loops_to is None else min(index, self._loops_to)
            return ViewCode()
        depth = len(self._open)
        self._open.append(key)
        try:
            found = _Body(self, code, names, owner).run(node)
        finally:
            self._open.pop()
        found.fields_complete = found.fields_complete and fits
        if self._loops_to is None or self._loops_to >= depth:
            self._loops_to = None
            self._read[key] = found  # Whole: nothing in it is waiting on a call still being read.
        return found

    def form(self, cls: type[BaseForm], prefix: str | None, where: str) -> ViewCode:
        """The names a form of ``cls`` reads from the data it is given."""
        key = (cls, prefix, where)
        if key in self._read:
            return self._read[key]
        self._read[key] = found = ViewCode()  # In place first: a form's method may build the same form.
        made = Made(cls, prefix, where)
        if prefix is None:
            found.fields_complete = False
        else:
            for name, form_field in cls.base_fields.items():  # type: ignore[attr-defined]  # Set by the metaclass.
                if not form_field.disabled:
                    self._widget(found, form_field, made.html_name(name), where)
        for function in _our_methods(cls):
            found.add(self._form_method(function, made))
        if found.picks_prefix:
            found.fields, found.fields_complete, found.picks_prefix = set(), False, False
        if self._loops_to is not None:  # A method led back to a call still being read, so this is a part.
            del self._read[key]
        return found

    def _form_method(self, function: types.FunctionType, made: Made) -> ViewCode:
        arguments = Arguments(is_open=True)
        if function.__name__ == "__init__":
            arguments.named = {"data": _sent(made.where), "files": _sent(FILE)}
        return self.call(function, arguments, made)

    @staticmethod
    def _widget(found: ViewCode, form_field: Any, name: str, where: str) -> None:
        """Add the name or names ``form_field``'s widget reads."""
        widget = form_field.widget
        if isinstance(widget, SPLIT_WIDGETS) or _is_ours(type(widget).value_from_datadict):
            found.fields_complete = False
            return
        found.fields.add((name, FILE if widget.needs_multipart_form else where))
        if isinstance(widget, ClearableFileInput) and not form_field.required:
            found.fields.add((widget.clear_checkbox_name(name), where))

    def _class_view(self, cls: type[View]) -> ViewCode:
        """A class based view: every method we wrote for it."""
        found = ViewCode(methods={name.upper() for name in cls.http_method_names if hasattr(cls, name)} - {"OPTIONS"})
        for function in _our_methods(cls):
            found.add(self.call(function, Arguments(is_open=True), Made(cls)))
        if issubclass(cls, FormMixin):
            # Which form it builds, and how, is settled as it runs.
            found.fields_complete = False
        return found

    @staticmethod
    def _outside(function: Any, arguments: Arguments) -> ViewCode:
        """Code that is not ours."""
        tracked = arguments.tracked()
        is_trusted = str(getattr(function, "__module__", "")).startswith(TRUSTED_MODULES)
        return ViewCode(fields_complete=not tracked or (is_trusted and tracked == _sent(REQUEST)), returns=NOTHING)

    def _definition(self, function: types.FunctionType) -> Definition | None:
        """The part of its file that defines ``function``; None when a line holds two that fit."""
        path = function.__code__.co_filename
        if path not in self._functions:
            self._functions[path] = _definitions(ast.parse(Path(path).read_text(encoding="utf-8")))
        return self._functions[path].get((function.__code__.co_name, function.__code__.co_firstlineno))


def _definitions(tree: ast.Module) -> dict[tuple[str, int], Definition]:
    """Every function in a file, by the name and first line its code object carries."""
    found: dict[tuple[str, int], Definition] = {}
    twice = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Lambda):
            key = ("<lambda>", node.lineno)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            key = (node.name, min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)]))
        else:
            continue
        if key in found:
            twice.add(key)
        found[key] = node
    return {key: node for key, node in found.items() if key not in twice}


def _is_ours(function: Any) -> bool:
    """Whether ``function`` is written in this repository."""
    code = getattr(function, "__code__", None)
    if code is None:
        return False
    path = Path(code.co_filename)
    return path.is_relative_to(settings.BASE_DIR) and "site-packages" not in path.parts


def _our_function(function: Any) -> types.FunctionType | None:
    """``function``, or the first of ours inside Django's decorators around it; None when none is."""
    while function is not None and not _is_ours(function):
        module = getattr(function, "__globals__", {}).get("__name__", "")
        if module.split(".")[0] not in ("django", "contextlib"):
            return None
        function = getattr(function, "__wrapped__", None)
    return function if isinstance(function, types.FunctionType) else None


def _our_methods(cls: type) -> list[types.FunctionType]:
    """Every method and property getter of ``cls`` written in this repository, its parents' too."""
    found = {}
    for owner in reversed(cls.__mro__):
        for name, member in vars(owner).items():
            function = member.fget if isinstance(member, property) else getattr(member, "func", member)
            if isinstance(function, types.FunctionType) and _is_ours(function):
                found[owner, name] = function
    return list(found.values())


def _bind(
    function: types.FunctionType,
    node: Definition,
    arguments: Arguments,
    owner: Made | None,
) -> tuple[dict[str, Value], bool]:
    """The values of ``function``'s parameters, and whether everything of the request found one."""
    given = ([] if owner is None else [frozenset({owner})]) + arguments.positional
    positional = [argument.arg for argument in (*node.args.posonlyargs, *node.args.args)]
    defaults = function.__defaults__ or ()
    fallback = {name: _known(value) for name, value in zip(positional[len(positional) - len(defaults) :], defaults)}
    fallback |= {name: _known(value) for name, value in (function.__kwdefaults__ or {}).items()}
    names = dict(zip(positional, given))
    parameters = positional + [argument.arg for argument in node.args.kwonlyargs]
    names |= {name: value for name, value in arguments.named.items() if name in parameters}
    for name in parameters:
        if name not in names:
            names[name] = fallback.get(name, NOTHING) | (NOTHING if arguments.is_open else frozenset())
    lost = [*given[len(positional) :], *(value for name, value in arguments.named.items() if name not in parameters)]
    is_form_init = owner is not None and issubclass(owner.cls, BaseForm) and function.__name__ == "__init__"
    for extra in (node.args.vararg, node.args.kwarg):
        if extra is not None:
            names[extra.arg] = frozenset({FORM_ARGUMENTS}) if is_form_init else NOTHING
    if owner is not None and issubclass(owner.cls, View) and "request" in parameters:
        names["request"] = _sent(REQUEST)
    if is_form_init:  # A form that takes no files reads none.
        return names, "data" in parameters or node.args.kwarg is not None
    return names, not any(_is_tracked(value) for value in lost)


class _Body(ast.NodeVisitor):
    """One function's body, read once from top to bottom.

    A name keeps everything it was ever given, so both sides of an ``if`` count.
    """

    def __init__(
        self, reader: FieldReader, function: types.FunctionType, names: dict[str, Value], owner: Made | None
    ) -> None:
        self.reader = reader
        self.function = function
        self.names = names
        self.owner = owner
        self.found = ViewCode()

    def run(self, node: Definition) -> ViewCode:
        if isinstance(node, ast.Lambda):
            self.found.returns = self.value(node.body)
        else:
            self.statements(node.body)
        self.found.returns = self.found.returns or NOTHING
        return self.found

    def lose(self, value: Value) -> None:
        """``value`` goes where it cannot be followed."""
        if _is_tracked(value):
            self.found.fields_complete = False

    # Statements

    def statements(self, nodes: Iterable[ast.stmt]) -> None:
        for node in nodes:
            self.visit(node)

    def visit_Assign(self, node: ast.Assign) -> Value:
        for target in node.targets:
            self.assign(target, node.value)
        return NOTHING

    def visit_AnnAssign(self, node: ast.AnnAssign) -> Value:
        if node.value is not None:
            self.assign(node.target, node.value)
        return NOTHING

    def visit_Return(self, node: ast.Return) -> Value:
        if node.value is not None:
            self.found.returns |= self.value(node.value)
        return NOTHING

    def visit_For(self, node: ast.For) -> Value:
        self.loop(node.target, node.iter)
        self.statements([*node.body, *node.orelse])
        return NOTHING

    def visit_With(self, node: ast.With) -> Value:
        for item in node.items:
            value = self.value(item.context_expr)
            if item.optional_vars is not None:
                self.store(item.optional_vars, value)
        self.statements(node.body)
        return NOTHING

    def visit_Delete(self, node: ast.Delete) -> Value:
        """Dropping a form's field, or a name from a copy, reads nothing."""
        return NOTHING

    def generic_visit(self, node: ast.AST) -> Value:
        self.children(node)
        return NOTHING

    def children(self, node: ast.AST) -> None:
        """Read whatever is inside ``node``, in order. A test (``if request.POST:``) reads no name."""
        for child in ast.iter_child_nodes(node):
            match child:
                case ast.stmt():
                    self.visit(child)
                case ast.expr():
                    value = self.value(child)
                    if not isinstance(node, (ast.If, ast.While, ast.Assert, ast.Expr)):
                        self.lose(value)
                case _:  # An except clause, a match case.
                    self.children(child)

    def visit_Import(self, node: ast.Import) -> Value:
        for alias in node.names:
            module = importlib.import_module(alias.name)
            top = alias.name.split(".")[0]
            self.bind(alias.asname or top, _known(module if alias.asname else importlib.import_module(top)))
        return NOTHING

    def visit_ImportFrom(self, node: ast.ImportFrom) -> Value:
        package = self.function.__globals__["__package__"]
        module = importlib.import_module("." * node.level + (node.module or ""), package)
        for alias in node.names:
            if not hasattr(module, alias.name):
                importlib.import_module(f"{module.__name__}.{alias.name}")
            self.bind(alias.asname or alias.name, _known(getattr(module, alias.name)))
        return NOTHING

    def visit_FunctionDef(self, node: ast.FunctionDef) -> Value:
        """A function inside the function: read in place, with the names around it."""
        arguments = node.args
        for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
            self.bind(argument.arg, _sent(REQUEST) if argument.arg == "request" else NOTHING)
        returns, self.found.returns = self.found.returns, frozenset()
        self.statements(node.body)
        self.lose(self.found.returns)
        self.found.returns = returns
        takes_request = any(argument.arg == "request" for argument in arguments.args)
        self.bind(node.name, frozenset({INNER}) if takes_request else NOTHING)
        return NOTHING

    def assign(self, target: ast.expr, node: ast.expr) -> None:
        both = isinstance(target, ast.Tuple) and isinstance(node, ast.Tuple) and len(target.elts) == len(node.elts)
        if both:
            for part, value in zip(target.elts, node.elts):  # type: ignore[attr-defined]  # Both are tuples.
                self.assign(part, value)
        else:
            self.store(target, self.value(node))

    def loop(self, target: ast.expr, over: ast.expr) -> None:
        values = self.value(over)
        self.lose(values)
        self.store(target, self.items(values))

    def items(self, values: Value) -> Value:
        """What a loop over ``values`` gives."""
        found: set[Atom] = set()
        for atom in values:
            items = atom.value if isinstance(atom, Known) else None
            if isinstance(items, (tuple, list, set, frozenset, dict)) and len(items) <= MOST_VALUES:
                found |= {Known(item) for item in items}
            else:
                found.add(UNKNOWN)
        return frozenset(found)

    def bind(self, name: str, value: Value) -> None:
        self.names[name] = self.names.get(name, frozenset()) | value

    def store(self, target: ast.expr, value: Value) -> None:
        match target:
            case ast.Name():
                self.bind(target.id, value)
            case ast.Tuple() | ast.List():
                self.store_parts(target.elts, value)
            case ast.Subscript():
                self.store_item(target, value)
            case ast.Attribute():
                self.store_attribute(target, value)
            case _:  # A starred name.
                self.lose(value)
                self.generic_visit(target)

    def store_parts(self, targets: list[ast.expr], value: Value) -> None:
        self.lose(value)
        rows = [atom.value for atom in value if isinstance(atom, Known) and isinstance(atom.value, tuple)]
        fits = len(rows) == len(value) and all(len(row) == len(targets) for row in rows)
        for index, target in enumerate(targets):
            self.store(target, frozenset(Known(row[index]) for row in rows) if fits else NOTHING)

    def store_item(self, target: ast.Subscript, value: Value) -> None:
        self.lose(value)
        key = self.value(target.slice)
        for atom in self.value(target.value):
            if isinstance(atom, FormFields):
                self.add_form_field(atom.owner, key, value)
            elif atom is FORM_ARGUMENTS:
                self.set_form_argument(key)

    def store_attribute(self, target: ast.Attribute, value: Value) -> None:
        self.lose(value)
        owners = self.value(target.value)
        if any(isinstance(atom, Made) and issubclass(atom.cls, BaseForm) for atom in owners):
            self.found.picks_prefix = self.found.picks_prefix or target.attr == "prefix"
            self.found.fields_complete = self.found.fields_complete and target.attr != "fields"

    def add_form_field(self, owner: Made, key: Value, value: Value) -> None:
        """``form.fields[key] = value``: a field whose name and kind the code shows, or one it does not."""
        names = _texts(key)
        kinds = {atom.cls for atom in value if isinstance(atom, Made) and issubclass(atom.cls, Field)}
        if names is None or owner.prefix is None or len(kinds) < len(value):
            self.found.fields_complete = False
            return
        for kind in kinds:
            where = FILE if issubclass(kind, FileField) else owner.where
            self.found.fields |= {(owner.html_name(name), where) for name in names}

    def set_form_argument(self, key: Value) -> None:
        """``kwargs[key] = ...`` in a form's ``__init__``."""
        names = _texts(key)
        if names is None or "prefix" in names:
            self.found.picks_prefix = True
        elif names & {"data", "files"}:
            self.found.fields_complete = False

    # Expressions

    def value(self, node: ast.expr) -> Value:
        """What is known about ``node``'s value."""
        found: Value = self.visit(node)
        return found

    def visit_Constant(self, node: ast.Constant) -> Value:
        return _known(node.value)

    def visit_Name(self, node: ast.Name) -> Value:
        return self.name(node.id)

    def visit_BoolOp(self, node: ast.BoolOp) -> Value:
        return frozenset[Atom]().union(*(self.value(part) for part in node.values))

    def visit_IfExp(self, node: ast.IfExp) -> Value:
        self.value(node.test)
        return self.value(node.body) | self.value(node.orelse)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Value:
        self.value(node.operand)
        return NOTHING

    def visit_NamedExpr(self, node: ast.NamedExpr) -> Value:
        value = self.value(node.value)
        self.store(node.target, value)
        return value

    def visit_Lambda(self, node: ast.Lambda) -> Value:
        for argument in node.args.args:
            self.bind(argument.arg, NOTHING)
        self.lose(self.value(node.body))
        return NOTHING

    def visit_JoinedStr(self, node: ast.JoinedStr) -> Value:
        return self.text(node.values)

    def visit_BinOp(self, node: ast.BinOp) -> Value:
        if isinstance(node.op, ast.Add):
            return self.text([node.left, node.right])
        return cast(Value, self.generic_visit(node))

    def visit_Tuple(self, node: ast.Tuple) -> Value:
        return self.collection(node.elts)

    def visit_List(self, node: ast.List) -> Value:
        return self.collection(node.elts)

    def visit_Set(self, node: ast.Set) -> Value:
        return self.collection(node.elts)

    def visit_ListComp(self, node: ast.ListComp) -> Value:
        return self.comprehension(node.generators, node.elt)

    def visit_SetComp(self, node: ast.SetComp) -> Value:
        return self.comprehension(node.generators, node.elt)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> Value:
        return self.comprehension(node.generators, node.elt)

    def visit_DictComp(self, node: ast.DictComp) -> Value:
        return self.comprehension(node.generators, node.key, node.value)

    def name(self, name: str) -> Value:
        if name in self.names:
            return self.names[name]
        function = self.function
        code = function.__code__
        if name in code.co_freevars:
            cell = (function.__closure__ or ())[code.co_freevars.index(name)]
            return _known(cell.cell_contents)
        if name in code.co_varnames or name in code.co_cellvars:
            return NOTHING
        for scope in (function.__globals__, vars(builtins)):
            if name in scope:
                return _known(scope[name])
        return NOTHING

    def visit_Attribute(self, node: ast.Attribute) -> Value:
        found: set[Atom] = set()
        for atom in self.value(node.value):
            found |= self.attribute_of(atom, node.attr)
        return frozenset(found) or NOTHING

    def attribute_of(self, atom: Atom, name: str) -> Value:
        match atom:
            case Sent(where="request"):
                if name in REQUEST_STREAMS:
                    self.found.fields_complete = False
                if name == "method":
                    return frozenset({METHOD})
                return _sent(REQUEST_PARTS[name]) if name in REQUEST_PARTS else NOTHING
            case Sent():  # A method that is passed on, not called here.
                self.found.fields_complete = False
                return NOTHING
            case Known(value=value) if isinstance(value, (types.ModuleType, type)):
                return _known(getattr(value, name)) if hasattr(value, name) else NOTHING
            case Known(value=value) if name == "value" and isinstance(type(value), ChoicesType):
                return _known(value.value)
            case Known(value=value) if isinstance(method := inspect.getattr_static(type(value), name, None), FUNCTION):
                return _known(types.MethodType(method, value))
            case Made():
                return self.member(atom, atom.cls.__mro__, name)
            case Parent():
                mro = atom.owner.cls.__mro__
                return self.member(atom.owner, mro[mro.index(atom.cls) + 1 :], name)
        return NOTHING

    def member(self, owner: Made, classes: Iterable[type], name: str) -> Value:
        """``owner.name``, looked up in ``classes`` without running a property."""
        if issubclass(owner.cls, BaseForm) and name in ("data", "files", "fields"):
            if owner.where == "":
                return NOTHING
            return {"data": _sent(owner.where), "files": _sent(FILE), "fields": frozenset({FormFields(owner)})}[name]
        if issubclass(owner.cls, View) and name == "request":
            return _sent(REQUEST)
        member = next((vars(cls)[name] for cls in classes if name in vars(cls)), None)
        if isinstance(member, types.FunctionType):
            return frozenset({Bound(member, owner)})
        if isinstance(member, (classmethod, staticmethod)):
            return _known(getattr(owner.cls, name))
        if isinstance(member, property) and _is_ours(member.fget):
            return self.enter(member.fget, Arguments(), owner)
        # An instance may hold another value under a plain name; a constant's name is a promise.
        return _known(member) if name.isupper() and member is not None else NOTHING

    def visit_Subscript(self, node: ast.Subscript) -> Value:
        key = self.value(node.slice)
        found: set[Atom] = set()
        for atom in self.value(node.value):
            if isinstance(atom, Sent):
                self.read_name(atom.where, key)
            elif atom is FORM_ARGUMENTS:
                found |= self.form_argument(key)
            elif isinstance(atom, Known) and isinstance(atom.value, dict) and len(atom.value) <= MOST_VALUES:
                found |= {Known(value) for value in atom.value.values()}
        return frozenset(found) or NOTHING

    def form_argument(self, key: Value) -> Value:
        """One of the ``*args`` or ``**kwargs`` a form is built with, by its place or its name."""
        places: dict[Any, Value] = {"data": _sent(FORM), 0: _sent(FORM), "files": _sent(FILE), 1: _sent(FILE)}
        found: set[Atom] = set()
        for atom in key:
            if isinstance(atom, Known) and isinstance(atom.value, (str, int)):
                found |= places.get(atom.value, NOTHING)
            else:
                self.found.fields_complete = False
        return frozenset(found)

    def read_name(self, where: str, key: Value) -> None:
        """The code reads the name or names ``key`` holds from ``where``."""
        names = _texts(key)
        if names is None or where in (REQUEST, BODY):
            self.found.fields_complete = False
        else:
            self.found.fields |= {(name, where) for name in names}

    def visit_Compare(self, node: ast.Compare) -> Value:
        left = self.value(node.left)
        for operator, right_node in zip(node.ops, node.comparators):
            right = self.value(right_node)
            if METHOD in left:
                tested = right if isinstance(operator, (ast.Eq, ast.NotEq)) else self.items(right)
                self.found.methods |= _texts(tested) or set()
            if isinstance(operator, (ast.In, ast.NotIn)):
                self.lose(left)
                for atom in right:
                    if isinstance(atom, Sent):
                        self.read_name(atom.where, left)
            left = right
        return NOTHING

    def text(self, parts: list[ast.expr]) -> Value:
        """A string put together from known parts, every way they can combine."""
        texts = [""]
        for part in parts:
            value = self.value(part.value if isinstance(part, ast.FormattedValue) else part)
            self.lose(value)
            words = _texts(value)
            is_plain = not isinstance(part, ast.FormattedValue) or (part.conversion == -1 and part.format_spec is None)
            texts = [text + word for text in texts for word in words] if is_plain and words is not None else []
        return frozenset(Known(text) for text in texts) if 0 < len(texts) <= MOST_VALUES else NOTHING

    def collection(self, nodes: list[ast.expr]) -> Value:
        values = [self.value(node) for node in nodes]
        for value in values:
            self.lose(value)
        items: list[Any] = []
        for node, value in zip(nodes, values):
            known = [atom.value for atom in value if isinstance(atom, Known)]
            if isinstance(node, ast.Starred) or not len(known) == len(value) == 1:
                return NOTHING
            items += known
        return _known(tuple(items))

    def comprehension(self, generators: list[ast.comprehension], *parts: ast.expr) -> Value:
        for generator in generators:
            self.loop(generator.target, generator.iter)
            for test in generator.ifs:
                self.value(test)
        for part in parts:
            self.lose(self.value(part))
        return NOTHING

    # Calls

    def visit_Call(self, node: ast.Call) -> Value:
        if isinstance(node.func, ast.Attribute):
            found: set[Atom] = set()
            base = self.value(node.func.value)
            for atom in base:
                found |= self.method_of(atom, node.func.attr, node)
            return frozenset(found) or NOTHING
        if isinstance(node.func, ast.Name) and node.func.id == "super" and self.owner is not None:
            # Python keeps the class a method is written in for its ``super()``, under this name.
            return frozenset(
                Parent(atom.value, self.owner) for atom in self.name("__class__") if isinstance(atom, Known)
            )
        return self.call_any(self.value(node.func), self.arguments(node))

    def method_of(self, atom: Atom, name: str, node: ast.Call) -> Value:
        """What ``atom.name(...)`` gives."""
        arguments = self.arguments(node)
        first = arguments.positional[0] if arguments.positional else NOTHING
        match atom:
            case Sent(where="body"):  # decode(), strip()
                return frozenset({atom})
            case Sent(where=where) if where != REQUEST:
                return self.sent_method(atom, name, first)
            case FormFields():
                self.found.fields_complete = self.found.fields_complete and name not in ADDS_FIELDS
                self.lose(arguments.tracked())
                return NOTHING
            case Mark(role="form arguments"):
                if name in ADDS_FIELDS:
                    self.set_form_argument(first)
                return self.form_argument(first)
            case Made(cls=cls) if name == "add_prefix" and issubclass(cls, BaseForm):
                names = None if atom.prefix is None else _texts(first)
                return frozenset(Known(atom.html_name(name)) for name in names) if names else NOTHING
        return self.call_any(self.attribute_of(atom, name), arguments)

    def sent_method(self, atom: Sent, name: str, key: Value) -> Value:
        """``request.POST.get("name")`` and its siblings."""
        if name in COPIES:
            return frozenset({atom})
        if name in READS_ONE:
            self.read_name(atom.where, key)
        elif name not in READS_NONE:  # items(), keys(): whatever was sent.
            self.found.fields_complete = False
        return NOTHING

    def arguments(self, node: ast.Call) -> Arguments:
        found = Arguments()
        for argument in node.args:
            value = self.value(argument.value if isinstance(argument, ast.Starred) else argument)
            if isinstance(argument, ast.Starred):
                found.is_open = True
                found.has_form_arguments = found.has_form_arguments or FORM_ARGUMENTS in value
            elif not found.is_open:
                found.positional.append(value)
            else:  # Its place is not known.
                self.lose(value)
        for keyword in node.keywords:
            value = self.value(keyword.value)
            if keyword.arg is None:
                found.is_open = True
                found.has_form_arguments = found.has_form_arguments or FORM_ARGUMENTS in value
            else:
                found.named[keyword.arg] = value
        return found

    def call_any(self, functions: Value, arguments: Arguments) -> Value:
        found: set[Atom] = set()
        if arguments.has_form_arguments and not any(isinstance(atom, Bound) for atom in functions):
            self.found.fields_complete = False  # Handed to something other than a parent's method.
        for atom in functions:
            match atom:
                case Known(value=None):
                    pass
                case Known(value=value):
                    found |= self.call_known(value, arguments)
                case Bound(function=function, owner=owner):
                    found |= self.call_bound(function, owner, arguments)
                case _:
                    self.lose(arguments.tracked() - (_sent(REQUEST) if atom is INNER else frozenset()))
                    found.add(UNKNOWN)
        return frozenset(found) or NOTHING

    def call_bound(self, function: types.FunctionType, owner: Made, arguments: Arguments) -> Value:
        if function.__name__ == "__init__" and issubclass(owner.cls, BaseForm) and not _is_ours(function):
            self.found.picks_prefix = self.found.picks_prefix or "prefix" in arguments.named
            return NOTHING
        return self.enter(function, arguments, owner)

    def call_known(self, value: Any, arguments: Arguments) -> Value:
        tracked = arguments.tracked()
        first = arguments.positional[0] if arguments.positional else NOTHING
        if value in HARMLESS_BUILTINS:
            return NOTHING
        if value is getattr:
            return self.get_attribute(arguments)
        if value is typing.cast:
            return arguments.positional[1]
        if value is dict and tracked and not arguments.named:
            return first
        if value is json.loads and tracked == _sent(BODY):
            return _sent(JSON)
        if isinstance(value, type):
            return self.build(value, arguments)
        if isinstance(value, types.MethodType) and isinstance(value.__func__, types.FunctionType):
            positional = [_known(value.__self__), *arguments.positional]
            return self.enter(value.__func__, Arguments(positional, arguments.named, arguments.is_open))
        return self.enter(value, arguments)

    def get_attribute(self, arguments: Arguments) -> Value:
        """``getattr(thing, "name", default)``, read as ``thing.name``."""
        thing, names = arguments.positional[:2]
        found: set[Atom] = set()
        for atom in thing:
            for name in names:
                if isinstance(name, Known):
                    found |= self.attribute_of(atom, name.value)
                elif isinstance(atom, Known) and isinstance(atom.value, types.ModuleType):
                    # ``getattr(messages, level)``: one of the module's functions.
                    found |= {Known(item) for item in vars(atom.value).values() if isinstance(item, FUNCTION)}
                else:
                    self.lose(thing)
        return frozenset(found) or NOTHING

    def build(self, cls: type, arguments: Arguments) -> Value:
        """An instance of ``cls``; a form that is given submitted data adds its fields."""
        tracked = arguments.tracked()
        if issubclass(cls, BaseForm):
            return self.build_form(cls, arguments)
        if issubclass(cls, BaseFormSet) or not _is_ours(cls.__init__):
            self.lose(tracked)
            return frozenset({Made(cls)})
        made = Made(cls)
        if tracked:
            self.enter(cls.__init__, arguments, made)  # type: ignore[misc]  # Read, not run.
        return frozenset({made})

    def build_form(self, cls: type[BaseForm], arguments: Arguments) -> Value:
        given = {atom.where for atom in arguments.tracked() if isinstance(atom, Sent)}
        prefix: str | None = cls.prefix or ""  # type: ignore[attr-defined]  # Django's own class attribute.
        if "prefix" in arguments.named:
            choices = _texts(arguments.named["prefix"]) or set()
            prefix = choices.pop() if len(choices) == 1 else None
        if REQUEST in given or BODY in given:
            self.found.fields_complete = False
        places = sorted(given & {FORM, QUERY, JSON})
        for where in places:
            self.found.add(self.reader.form(cls, prefix, where))
        return frozenset({Made(cls, prefix, places[0] if places else "")})

    def enter(self, function: Any, arguments: Arguments, owner: Made | None = None) -> Value:
        """Read ``function`` too, when something of the request or a form reaches it, and give what it returns."""
        carries = owner is not None and issubclass(owner.cls, (BaseForm, View))
        if not carries and not arguments.tracked() and not arguments.has_form():
            return NOTHING
        found = self.reader.call(function, arguments, owner)
        self.found.add(found)
        return found.returns or NOTHING


def declared_methods(callback: Any) -> frozenset[str]:
    """The methods ``require_POST`` and its siblings allow on ``callback``; empty when none is there."""
    allowed: frozenset[str] = frozenset()
    while callback is not None:
        names = getattr(getattr(callback, "__code__", None), "co_freevars", ())
        if "request_method_list" in names:
            methods = frozenset(callback.__closure__[names.index("request_method_list")].cell_contents)
            allowed = allowed & methods if allowed else methods
        callback = getattr(callback, "__wrapped__", None)
    return allowed
