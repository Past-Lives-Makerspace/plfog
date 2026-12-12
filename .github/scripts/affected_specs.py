"""Pick the specs a pull request runs in CI's ``affected`` job (#1192).

The full suite is about 30,000 specs and takes hours, so a pull request runs only what its diff
can reasonably break, and the nightly full run (``nightly.yml``) catches the rest:

- a spec file the diff adds or changes runs itself;
- a change inside an app runs every spec of that app: the app folder (its ``spec/`` folders) and
  ``tests/<app>/``. A template under ``templates/<app>/`` counts as that app;
- a ``conftest.py`` under ``tests/`` or a ``spec/`` folder runs the folder it sits in;
- a file under ``static/`` runs the spec files that name it (``hub.css``), since no Python runs a
  stylesheet or a script and only a spec that reads the file can break;
- any change under ``templates/`` or ``static/`` also runs the lint specs at the top of ``tests/``,
  which read every template and stylesheet;
- ``.github/`` and ``scripts/`` run ``tests/scripts/``, where their specs live, except the files
  that decide how the suite itself runs (``FULL_SUITE_FILES``);
- a changelog fragment runs the spec files that read the changelog (they name ``CHANGELOG`` or
  ``changelog.d``), since a fragment changes ``CHANGELOG`` and ``VERSION`` at import (#1632);
- docs, mockups, the mobile app and e2e specs run nothing here (the ``e2e`` check covers the
  last);
- anything else (settings, the root conftest, requirements, shared templates, test factories, the
  CI workflows) runs the full suite, because no folder bounds what it can break.

Prints the pytest paths one per line, ``.`` alone for the full suite, and nothing when no spec
applies. Stdlib only, so the job that runs it installs nothing.

Usage: ``python .github/scripts/affected_specs.py <base>`` from the repository root, with the
base commit fetched. The diff is ``<base>...HEAD``, against the merge base. On a pull request CI
passes ``HEAD^1``, the first parent of the merge ref, so the files ``main`` gained since the PR's
event are not counted as the PR's own (#1646); in the merge queue it passes the queue's base.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
from collections.abc import Iterable
from typing import Protocol

#: The Django apps with specs of their own. ``api`` is not an installed app but has its own
#: ``tests/api/``, so it maps the same way.
APPS = (
    "airtable_sync",
    "api",
    "billing",
    "classes",
    "core",
    "hours",
    "hq",
    "hub",
    "kiln",
    "membership",
    "polls",
    "sell",
    "social",
    "tours",
)

#: What pytest is given for the whole suite.
FULL = "."

#: Files that decide how the suite runs; changing one must prove the whole suite still runs.
FULL_SUITE_FILES = (
    ".github/workflows/ci.yml",
    ".github/workflows/nightly.yml",
    ".github/workflows/specs.yml",
    ".github/scripts/affected_specs.py",
)

#: Changelog fragments, which ``plfog/version.py`` folds into ``CHANGELOG`` and ``VERSION``.
CHANGELOG_PREFIX = "changelog.d/"

#: What a spec that reads the changelog names in its source.
CHANGELOG_MARKERS = ("CHANGELOG", "changelog.d")

#: Paths no Python spec reads.
NO_SPEC_PREFIXES = ("docs/", "mockups/", "mobile/", "tests/e2e/", ".claude/")
NO_SPEC_SUFFIXES = (".md",)

SCRIPT_SPECS = "tests/scripts/"


class Checkout(Protocol):
    """What the selection needs to know about the files on disk."""

    def exists(self, path: str) -> bool:
        """Whether ``path`` is in the checkout; a deleted spec file is not run."""

    def lint_specs(self) -> list[str]:
        """The spec files at the top of ``tests/``, which lint every template and stylesheet."""

    def specs_naming(self, name: str) -> list[str]:
        """The spec files whose source contains ``name``."""


def is_spec_file(path: str) -> bool:
    """Whether pytest collects ``path`` as a spec file (``python_files`` in pyproject.toml)."""
    name = path.rsplit("/", 1)[-1]
    return path.endswith(".py") and (name.endswith("_spec.py") or name.startswith("test_"))


def _app_paths(app: str, checkout: Checkout) -> list[str]:
    return [path for path in (f"{app}/", f"tests/{app}/") if checkout.exists(path)]


def _changelog_readers(checkout: Checkout) -> list[str]:
    return [spec for marker in CHANGELOG_MARKERS for spec in checkout.specs_naming(marker)]


def paths_for(path: str, checkout: Checkout) -> list[str] | None:
    """The pytest paths one changed file asks for: a list (maybe empty), or None for the full suite.

    Args:
        path: A changed file, relative to the repository root.
        checkout: The files on disk.
    """
    if path in FULL_SUITE_FILES:
        return None
    if path.startswith(NO_SPEC_PREFIXES):
        return []
    if path.startswith((".github/", "scripts/")):
        return [SCRIPT_SPECS]
    if path.endswith(NO_SPEC_SUFFIXES):
        return []
    if path.startswith(CHANGELOG_PREFIX):
        return _changelog_readers(checkout)
    if is_spec_file(path):
        return [path] if checkout.exists(path) else []
    return _code_paths(path, checkout)


def _code_paths(path: str, checkout: Checkout) -> list[str] | None:
    """What a file under an app, ``static/``, ``templates/`` or a conftest asks for; else the suite."""
    if (path.startswith("tests/") or "/spec/" in path) and path.endswith("/conftest.py"):
        return [path.removesuffix("conftest.py")]
    parts = path.split("/")
    if parts[0] == "static":
        return checkout.lint_specs() + checkout.specs_naming(parts[-1])
    if parts[0] == "templates" and len(parts) > 2 and parts[1] in APPS:
        return checkout.lint_specs() + _app_paths(parts[1], checkout)
    if parts[0] in APPS and len(parts) > 1:
        return _app_paths(parts[0], checkout)
    return None


def select(changed: Iterable[str], checkout: Checkout) -> list[str]:
    """The pytest arguments for a whole diff: ``[FULL]`` when any file asks for the full suite.

    A path inside a selected folder is dropped, so pytest never collects a spec twice.
    """
    selected: set[str] = set()
    for path in changed:
        wanted = paths_for(path, checkout)
        if wanted is None:
            return [FULL]
        selected.update(wanted)
    folders = {path for path in selected if path.endswith("/")}
    return sorted(
        path for path in selected if not any(path != folder and path.startswith(folder) for folder in folders)
    )


class DiskCheckout:
    """The checkout under ``root``, its spec sources read once on first use."""

    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        self._sources: dict[str, str] | None = None

    def exists(self, path: str) -> bool:
        return (self.root / path).exists()

    def lint_specs(self) -> list[str]:
        return sorted(path.relative_to(self.root).as_posix() for path in (self.root / "tests").glob("*_spec.py"))

    def specs_naming(self, name: str) -> list[str]:
        if self._sources is None:
            self._sources = {
                path.relative_to(self.root).as_posix(): path.read_text()
                for path in self.root.rglob("*_spec.py")
                if not {".venv", "node_modules", "e2e"} & set(path.relative_to(self.root).parts)
            }
        return sorted(path for path, source in self._sources.items() if name in source)


def changed_files(base: str) -> list[str]:
    """Every file the diff from the merge base touches, a rename as both its old and new path."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: affected_specs.py <base-sha>", file=sys.stderr)
        return 2
    for path in select(changed_files(argv[1]), DiskCheckout(pathlib.Path.cwd())):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
