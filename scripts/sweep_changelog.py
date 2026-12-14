"""Sweep ``changelog.d/`` into ``changelog/history.json`` and move ``changelog/base.json``.

The sweep is the housekeeping step ``changelog.d/README.md`` describes: every fragment that
has shipped is frozen into history under the version it shipped as, ``base.json`` moves to
the version the fold of those fragments reaches, and their files are deleted. Nothing about
the version changes; a sweep is exactly neutral, which is what lets a ``major`` fragment added
right after it fold to an exact ``X.0.0`` rather than ``X.<minors so far>.<patches so far>``.
Every app store release is a major, so the sweep runs before each one.

**Where a swept entry's version comes from.** A fragment carries no version of its own (see
``plfog/changelog.py``), and ``core.release_email.current_release_entries`` treats a history
entry without one as still unswept, so every frozen entry needs the number it shipped under.
The tree does not record merge order, but ``git`` does: the first-parent commit on ``main``
that added the fragment is the push that shipped it, and folding the fragments in that
commit's tree over that commit's ``base.json`` is the version ``release.yml`` tagged. That is
computed here per fragment, so a sweep never guesses a number. Only the ``bump`` of each
fragment in those old trees is read, once per blob, so an old fragment naming a feature the
registry has since dropped cannot stop a sweep, and seven hundred fragments take seconds.

**What gets swept, and what is left.** Each fragment in ``changelog.d/`` is one of three kinds,
decided against ``--ref``:

- on the tip of ``--ref``: shipped. Frozen (a ``members`` one as an entry, shaped exactly as
  ``compose_changelog`` renders it plus its ``version``; an ``internal`` one with no entry,
  as the changelog already leaves it out), counted into the new base, and deleted;
- added on ``--ref`` once but gone from its tip: a sweep on ``main`` already froze it, so the
  file is deleted and nothing is frozen or counted twice;
- never added on ``--ref``: this branch's own fragment, not shipped. Left in place, so a
  release branch can carry its ``major`` through the sweep and fold to ``X.0.0`` over the
  new base.

That is what makes it safe to re-run: after merging a newer ``main``, a second run freezes only
the fragments that arrived since, and a run with nothing to sweep changes nothing.

Fetch first, so ``origin/main`` is the ``main`` you are sweeping, and check the plan before
writing::

    .venv/bin/python scripts/sweep_changelog.py            # print the plan, touch nothing
    .venv/bin/python scripts/sweep_changelog.py --write    # apply it

Stdlib plus ``plfog.changelog``; no Django.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from plfog.changelog import Fragment, fold_version, load_base, load_fragments, load_history, parse_version  # noqa: E402
from plfog.version import BASE_PATH, FRAGMENTS_PATH, HISTORY_PATH  # noqa: E402

#: The pathspec every git question is about. A fragment is identified by this relative path
#: whatever directory ``FRAGMENTS_PATH`` resolves to, because it is what ``git log`` prints.
_PATHSPEC = "changelog.d/*.toml"


def _git(*args: str) -> str:
    """Run git in the repo root and return stdout, exiting loudly on any failure.

    A sweep that could not read history would freeze entries under invented numbers, so there
    is no fallback: git declining to answer ends the run.
    """
    completed = subprocess.run(["git", *args], capture_output=True, text=True, check=False, cwd=_REPO_ROOT)
    if completed.returncode:
        sys.exit(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout


def adding_commits(ref: str) -> dict[str, str]:
    """Each fragment's path mapped to the first-parent commit on ``ref`` that added it.

    Walks newest first, so a fragment deleted and added again resolves to its latest arrival,
    which is the push that shipped what the file says now.
    """
    out = _git("log", "--first-parent", "--diff-filter=A", "--name-only", "--format=%H", ref, "--", _PATHSPEC)
    adders: dict[str, str] = {}
    commit = ""
    for line in out.splitlines():
        if not line.strip():
            continue
        if "/" in line:
            adders.setdefault(line, commit)
        else:
            commit = line
    return adders


def fragment_blobs(commit: str) -> dict[str, str]:
    """Each fragment path in ``commit``'s tree mapped to its blob id (``git ls-tree``)."""
    blobs: dict[str, str] = {}
    for line in _git("ls-tree", commit, "changelog.d/").splitlines():
        meta, _, path = line.partition("\t")
        if path.endswith(".toml"):
            blobs[path] = meta.split()[2]
    return blobs


@dataclass
class History:
    """What git says about ``ref``, read once and cached: who added each fragment, and the versions."""

    ref: str
    adders: dict[str, str] = field(default_factory=dict)
    tip: set[str] = field(default_factory=set)
    _bumps: dict[str, str] = field(default_factory=dict)
    _versions: dict[str, str] = field(default_factory=dict)

    @classmethod
    def read(cls, ref: str) -> History:
        return cls(ref=ref, adders=adding_commits(ref), tip=set(fragment_blobs(ref)))

    def bump(self, blob: str) -> str:
        """The ``bump`` a fragment blob declares, read once per blob."""
        if blob not in self._bumps:
            self._bumps[blob] = str(tomllib.loads(_git("cat-file", "-p", blob)).get("bump", ""))
        return self._bumps[blob]

    def version_at(self, commit: str) -> str:
        """The version the tree at ``commit`` folds to: what that push tagged."""
        if commit not in self._versions:
            base = json.loads(_git("show", f"{commit}:changelog/base.json"))["version"]
            stubs = [
                Fragment(
                    path=pathlib.Path(path),
                    bump=self.bump(blob),
                    audience="internal",
                    date="",
                    title="",
                    changes=(),
                    screenshot="",
                )
                for path, blob in fragment_blobs(commit).items()
            ]
            self._versions[commit] = fold_version(base, stubs)
        return self._versions[commit]


@dataclass
class Plan:
    """One sweep: the entries to freeze (newest first), the files to delete, and what stays."""

    entries: list[dict[str, Any]]
    swept: list[Fragment]
    already_swept: list[Fragment]
    kept: list[Fragment]
    old_base: str
    new_base: str


def plan(ref: str) -> Plan:
    """Sort every fragment in ``changelog.d/`` into swept, already swept and kept (module docstring).

    Entries are newest first by the version each shipped as, the order ``history.json`` keeps
    (``tests/plfog/changelog_spec.py`` holds it to that); a tie keeps ``load_fragments``' order,
    newest first by date.
    """
    history = History.read(ref)
    old_base = load_base(BASE_PATH)
    swept: list[Fragment] = []
    already_swept: list[Fragment] = []
    kept: list[Fragment] = []
    entries: list[dict[str, Any]] = []
    for fragment in load_fragments(FRAGMENTS_PATH):
        rel = f"changelog.d/{fragment.path.name}"
        if rel in history.tip:
            swept.append(fragment)
            if fragment.is_member_facing:
                entries.append({"version": history.version_at(history.adders[rel]), **fragment.as_entry()})
        elif rel in history.adders:
            already_swept.append(fragment)
        else:
            kept.append(fragment)
    entries.sort(key=lambda entry: parse_version(entry["version"]), reverse=True)
    return Plan(entries, swept, already_swept, kept, old_base, fold_version(old_base, swept))


def _report(sweep_plan: Plan, ref: str) -> None:
    """Print what the plan moves, drops and keeps."""
    for entry in sweep_plan.entries:
        print(f"  v{entry['version']:<10} {entry['date']}  {entry['title']}")
    for fragment in sweep_plan.already_swept:
        print(f"  already swept on {ref}, deleting: {fragment.path.name}")
    for fragment in sweep_plan.kept:
        print(f"  not on {ref} yet, kept: {fragment.path.name}")
    internal = len(sweep_plan.swept) - len(sweep_plan.entries)
    print(
        f"{len(sweep_plan.swept)} fragments to sweep ({len(sweep_plan.entries)} entries to freeze, {internal} internal); "
        f"base.json {sweep_plan.old_base} -> {sweep_plan.new_base}"
    )


def sweep(ref: str, *, write: bool) -> None:
    """Print the plan for ``ref`` and, with ``write``, apply it to the three files."""
    sweep_plan = plan(ref)
    if not sweep_plan.swept and not sweep_plan.already_swept:
        print(f"Nothing to sweep: no fragment in changelog.d/ is on {ref}.")
        return
    _report(sweep_plan, ref)
    if not write:
        print("Plan only. Re-run with --write to apply.")
        return
    if sweep_plan.swept:
        history = sweep_plan.entries + load_history(HISTORY_PATH)
        HISTORY_PATH.write_text(json.dumps(history, indent=2) + "\n", encoding="utf-8")
        BASE_PATH.write_text(json.dumps({"version": sweep_plan.new_base}, indent=2) + "\n", encoding="utf-8")
    for fragment in sweep_plan.swept + sweep_plan.already_swept:
        fragment.path.unlink()
    print("Swept.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Freeze changelog.d/ into changelog/history.json.")
    parser.add_argument("--ref", default="origin/main", help="The branch whose history says what shipped.")
    parser.add_argument("--write", action="store_true", help="Apply the sweep. Without it, only print the plan.")
    args = parser.parse_args(argv)
    sweep(args.ref, write=args.write)


if __name__ == "__main__":
    main()
