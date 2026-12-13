"""Every repo file path an app ``AGENTS.md`` names in backticks must exist (#1649).

Agents read these files as instruction, so a path that was renamed or deleted sends them looking
for code that is not there. A path counts when it has a ``/`` and ends in a file extension; it
may be written from the repo root, from the app's own directory, or as a template name under
``templates/`` or ``templates/<app>/`` (``partials/_row.html``). A ``:line`` or ``::symbol``
suffix is dropped, and anything with a glob or placeholder character is not a path.
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
_PATH_RE = re.compile(
    r"`([A-Za-z0-9_.\-/]+/[A-Za-z0-9_.\-]+\.(?:py|html|md|yml|yaml|css|js|json|toml|txt|sh))(?::[^`]*)?`"
)


def _named_paths(text: str) -> set[str]:
    return set(_PATH_RE.findall(text))


def _missing(doc: pathlib.Path) -> list[str]:
    roots = (ROOT, doc.parent, ROOT / "templates", ROOT / "templates" / doc.parent.name)
    return sorted(p for p in _named_paths(doc.read_text()) if not any((root / p).exists() for root in roots))


def describe_app_agents_docs():
    def it_finds_backticked_paths_and_drops_line_suffixes():
        text = "See `hub/views.py:12`, `core/tasks.py::run` and `views.py`, not `hub/*.py` or `a/<b>.html`."
        assert _named_paths(text) == {"hub/views.py", "core/tasks.py"}

    def it_names_only_files_that_exist():
        docs = sorted(ROOT.glob("*/AGENTS.md"))
        assert docs
        missing = {str(doc.relative_to(ROOT)): _missing(doc) for doc in docs}
        assert {doc: paths for doc, paths in missing.items() if paths} == {}
