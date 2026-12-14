"""BDD specs for ``scripts/sweep_changelog.py``.

Loaded from its file path via ``importlib`` like the release scripts' specs. Git is faked
with exact-argument answers (the pattern of ``release_plan_spec.py``), because the sweep's
whole job is *which* commit it asks about and what it folds there: a fake that ignored its
arguments would stamp every entry with the same number and pass.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from types import ModuleType

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "sweep_changelog.py"

# Two commits that are not each other: the push that shipped the first fragment, and the
# later push that shipped the other two.
_FIRST_PUSH = "a" * 40
_SECOND_PUSH = "b" * 40

_MEMBER = 'bump = "minor"\ndate = "2026-09-13"\ntitle = "A visible thing"\nchanges = ["It happened."]\n'
_FIX = 'bump = "patch"\ndate = "2026-09-14"\ntitle = "A fix"\nchanges = ["It is fixed."]\n'
_INTERNAL = 'bump = "patch"\naudience = "internal"\n'
_MAJOR = 'bump = "major"\ndate = "2026-09-15"\ntitle = "The app"\nchanges = ["A new app."]\n'
# A fragment from an old tree naming a feature no registry knows: only its bump is read.
_OLD_FEATURE = 'bump = "minor"\ndate = "2026-09-13"\ntitle = "Old"\nchanges = ["Old."]\nfeature = "gone.feature"\n'
_BASE = '{"version": "1.62.1"}'

_LOG = (
    "log",
    "--first-parent",
    "--diff-filter=A",
    "--name-only",
    "--format=%H",
    "origin/main",
    "--",
    "changelog.d/*.toml",
)


def _ls_tree(*paths: str) -> str:
    """``git ls-tree <commit> changelog.d/`` output naming each path with a blob id of its own."""
    lines = [f"100644 blob {'1' * 40}\tchangelog.d/README.md"]
    lines += [f"100644 blob {_blob(path)}\t{path}" for path in paths]
    return "\n".join(lines) + "\n"


def _blob(path: str) -> str:
    return pathlib.Path(path).stem.split("-")[0].rjust(40, "0")


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sweep_changelog", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: a dataclass resolves its own module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fake_git(module: ModuleType, monkeypatch, answers: dict[tuple[str, ...], str]) -> list[tuple[str, ...]]:
    """Replace ``_git`` with a fake that answers only the exact calls in ``answers``."""
    asked: list[tuple[str, ...]] = []

    def _git(*args: str) -> str:
        asked.append(args)
        if args not in answers:
            raise AssertionError(f"unexpected git call: {args}")
        return answers[args]

    monkeypatch.setattr(module, "_git", _git)
    return asked


_FIRST = "changelog.d/10-first.toml"
_SECOND = ("changelog.d/10-first.toml", "changelog.d/11-fix.toml", "changelog.d/12-tooling.toml")


def _history_answers() -> dict[tuple[str, ...], str]:
    """What git says about a main where the first push added one fragment and the second two."""
    return {
        _LOG: (f"{_SECOND_PUSH}\nchangelog.d/11-fix.toml\nchangelog.d/12-tooling.toml\n\n{_FIRST_PUSH}\n{_FIRST}\n"),
        ("ls-tree", "origin/main", "changelog.d/"): _ls_tree(*_SECOND),
        ("show", f"{_FIRST_PUSH}:changelog/base.json"): _BASE,
        ("ls-tree", _FIRST_PUSH, "changelog.d/"): _ls_tree(_FIRST),
        ("show", f"{_SECOND_PUSH}:changelog/base.json"): _BASE,
        ("ls-tree", _SECOND_PUSH, "changelog.d/"): _ls_tree(*_SECOND),
        ("cat-file", "-p", _blob("10-first")): _MEMBER,
        ("cat-file", "-p", _blob("11-fix")): _FIX,
        ("cat-file", "-p", _blob("12-tooling")): _INTERNAL,
    }


@pytest.fixture
def tree(tmp_path: pathlib.Path, monkeypatch) -> tuple[ModuleType, pathlib.Path]:
    """The script pointed at a scratch changelog tree with three unswept fragments."""
    module = _load_script()
    fragments = tmp_path / "changelog.d"
    fragments.mkdir()
    (fragments / "10-first.toml").write_text(_MEMBER, encoding="utf-8")
    (fragments / "11-fix.toml").write_text(_FIX, encoding="utf-8")
    (fragments / "12-tooling.toml").write_text(_INTERNAL, encoding="utf-8")
    (fragments / "README.md").write_text("# not a fragment\n", encoding="utf-8")
    history = tmp_path / "history.json"
    history.write_text(
        json.dumps([{"version": "1.62.1", "date": "2026-09-01", "title": "Frozen", "changes": ["Old."]}]),
        encoding="utf-8",
    )
    base = tmp_path / "base.json"
    base.write_text(_BASE, encoding="utf-8")
    monkeypatch.setattr(module, "FRAGMENTS_PATH", fragments)
    monkeypatch.setattr(module, "HISTORY_PATH", history)
    monkeypatch.setattr(module, "BASE_PATH", base)
    return module, tmp_path


def _names(tmp_path: pathlib.Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "changelog.d").iterdir())


def describe_git():
    def it_returns_stdout_when_git_answers():
        module = _load_script()
        assert module._git("rev-parse", "--is-inside-work-tree").strip() == "true"

    def it_exits_rather_than_guess_when_git_fails():
        module = _load_script()
        with pytest.raises(SystemExit, match="failed"):
            module._git("rev-parse", "--verify", "refs/heads/no-such-branch-for-the-sweep-spec")


def describe_adding_commits():
    def it_maps_each_fragment_to_the_first_parent_commit_that_added_it(monkeypatch):
        module = _load_script()
        _fake_git(module, monkeypatch, _history_answers())

        assert module.adding_commits("origin/main") == {
            "changelog.d/10-first.toml": _FIRST_PUSH,
            "changelog.d/11-fix.toml": _SECOND_PUSH,
            "changelog.d/12-tooling.toml": _SECOND_PUSH,
        }

    def it_keeps_the_newest_arrival_of_a_fragment_added_twice(monkeypatch):
        # Newest first in the log, so the first sighting is the latest push.
        module = _load_script()
        _fake_git(
            module,
            monkeypatch,
            {_LOG: f"{_SECOND_PUSH}\nchangelog.d/10-first.toml\n\n{_FIRST_PUSH}\nchangelog.d/10-first.toml\n"},
        )

        assert module.adding_commits("origin/main") == {"changelog.d/10-first.toml": _SECOND_PUSH}


def describe_fragment_blobs():
    def it_maps_each_toml_in_the_tree_to_its_blob_and_skips_the_readme(monkeypatch):
        module = _load_script()
        _fake_git(module, monkeypatch, _history_answers())

        assert module.fragment_blobs(_FIRST_PUSH) == {_FIRST: _blob("10-first")}


def describe_version_at():
    def it_folds_the_fragments_in_that_commits_tree_over_its_base(monkeypatch):
        module = _load_script()
        _fake_git(module, monkeypatch, _history_answers())
        history = module.History(ref="origin/main")

        assert history.version_at(_FIRST_PUSH) == "1.63.0"
        assert history.version_at(_SECOND_PUSH) == "1.63.2"

    def it_reads_each_blob_and_each_commit_once(monkeypatch):
        module = _load_script()
        asked = _fake_git(module, monkeypatch, _history_answers())
        history = module.History(ref="origin/main")

        history.version_at(_FIRST_PUSH)
        history.version_at(_SECOND_PUSH)
        history.version_at(_SECOND_PUSH)

        assert asked.count(("cat-file", "-p", _blob("10-first"))) == 1
        assert asked.count(("show", f"{_SECOND_PUSH}:changelog/base.json")) == 1

    def it_reads_only_the_bump_of_an_old_fragment_the_registry_no_longer_accepts(monkeypatch):
        module = _load_script()
        answers = _history_answers()
        answers[("cat-file", "-p", _blob("10-first"))] = _OLD_FEATURE
        _fake_git(module, monkeypatch, answers)

        assert module.History(ref="origin/main").version_at(_FIRST_PUSH) == "1.63.0"


def describe_plan():
    def it_stamps_each_member_facing_entry_with_the_version_its_push_folded_to(tree, monkeypatch):
        module, _ = tree
        _fake_git(module, monkeypatch, _history_answers())

        result = module.plan("origin/main")

        assert [(e["version"], e["title"]) for e in result.entries] == [
            ("1.63.2", "A fix"),
            ("1.63.0", "A visible thing"),
        ]
        # The frozen entry is the fragment exactly as the changelog renders it, plus its version.
        assert result.entries[0] == {
            "version": "1.63.2",
            "date": "2026-09-14",
            "title": "A fix",
            "changes": ["It is fixed."],
            "slug": "11-fix",
            "audiences": ["members"],
            "feature": "",
            "guidance": "none",
        }
        assert (result.old_base, result.new_base) == ("1.62.1", "1.63.2")

    def it_orders_entries_by_the_version_they_shipped_as_not_their_date(tree, monkeypatch):
        # history.json stays newest first by version: a slow PR dated early but merged late
        # sits above what shipped before it.
        module, tmp_path = tree
        (tmp_path / "changelog.d" / "11-fix.toml").write_text(
            _FIX.replace("2026-09-14", "2026-09-01"), encoding="utf-8"
        )
        _fake_git(module, monkeypatch, _history_answers())

        result = module.plan("origin/main")

        assert [(e["version"], e["date"]) for e in result.entries] == [
            ("1.63.2", "2026-09-01"),
            ("1.63.0", "2026-09-13"),
        ]

    def it_gives_an_internal_fragment_no_entry_but_counts_it(tree, monkeypatch):
        module, _ = tree
        _fake_git(module, monkeypatch, _history_answers())

        result = module.plan("origin/main")

        assert len(result.entries) == 2
        assert len(result.swept) == 3

    def it_keeps_a_fragment_the_ref_never_added_and_folds_without_it(tree, monkeypatch):
        # A release branch's own major: it stays, so it folds to X.0.0 over the new base.
        module, tmp_path = tree
        (tmp_path / "changelog.d" / "20-app.toml").write_text(_MAJOR, encoding="utf-8")
        _fake_git(module, monkeypatch, _history_answers())

        result = module.plan("origin/main")

        assert [f.path.name for f in result.kept] == ["20-app.toml"]
        assert result.new_base == "1.63.2"

    def it_drops_without_counting_a_fragment_the_ref_added_and_has_since_swept(tree, monkeypatch):
        module, _ = tree
        answers = _history_answers()
        answers[("ls-tree", "origin/main", "changelog.d/")] = _ls_tree(
            "changelog.d/11-fix.toml", "changelog.d/12-tooling.toml"
        )
        _fake_git(module, monkeypatch, answers)

        result = module.plan("origin/main")

        assert [f.path.name for f in result.already_swept] == ["10-first.toml"]
        assert [e["title"] for e in result.entries] == ["A fix"]
        assert result.new_base == "1.62.3"


def describe_sweep():
    def it_only_prints_the_plan_without_write(tree, monkeypatch, capsys):
        module, tmp_path = tree
        _fake_git(module, monkeypatch, _history_answers())

        module.sweep("origin/main", write=False)

        out = capsys.readouterr().out
        assert "3 fragments to sweep (2 entries to freeze, 1 internal); base.json 1.62.1 -> 1.63.2" in out
        assert "Plan only" in out
        assert _names(tmp_path) == ["10-first.toml", "11-fix.toml", "12-tooling.toml", "README.md"]
        assert json.loads((tmp_path / "base.json").read_text(encoding="utf-8")) == {"version": "1.62.1"}

    def it_freezes_moves_the_base_and_deletes_the_fragments_with_write(tree, monkeypatch, capsys):
        module, tmp_path = tree
        _fake_git(module, monkeypatch, _history_answers())

        module.sweep("origin/main", write=True)

        history = json.loads((tmp_path / "history.json").read_text(encoding="utf-8"))
        assert [e["version"] for e in history] == ["1.63.2", "1.63.0", "1.62.1"]
        assert history[-1]["title"] == "Frozen"
        assert json.loads((tmp_path / "base.json").read_text(encoding="utf-8")) == {"version": "1.63.2"}
        assert _names(tmp_path) == ["README.md"]
        assert (tmp_path / "history.json").read_text(encoding="utf-8").endswith("\n")
        assert "Swept." in capsys.readouterr().out

    def it_leaves_the_branchs_own_fragment_and_says_so(tree, monkeypatch, capsys):
        module, tmp_path = tree
        (tmp_path / "changelog.d" / "20-app.toml").write_text(_MAJOR, encoding="utf-8")
        _fake_git(module, monkeypatch, _history_answers())

        module.sweep("origin/main", write=True)

        assert "not on origin/main yet, kept: 20-app.toml" in capsys.readouterr().out
        assert _names(tmp_path) == ["20-app.toml", "README.md"]

    def it_deletes_an_already_swept_fragment_and_leaves_history_and_base_alone(tree, monkeypatch, capsys):
        module, tmp_path = tree
        for name in ("11-fix.toml", "12-tooling.toml"):
            (tmp_path / "changelog.d" / name).unlink()
        before = (tmp_path / "history.json").read_text(encoding="utf-8")
        answers = _history_answers()
        answers[("ls-tree", "origin/main", "changelog.d/")] = _ls_tree()
        _fake_git(module, monkeypatch, answers)

        module.sweep("origin/main", write=True)

        assert "already swept on origin/main, deleting: 10-first.toml" in capsys.readouterr().out
        assert _names(tmp_path) == ["README.md"]
        assert (tmp_path / "history.json").read_text(encoding="utf-8") == before
        assert json.loads((tmp_path / "base.json").read_text(encoding="utf-8")) == {"version": "1.62.1"}

    def it_changes_nothing_when_run_again(tree, monkeypatch, capsys):
        module, tmp_path = tree
        (tmp_path / "changelog.d" / "20-app.toml").write_text(_MAJOR, encoding="utf-8")
        answers = _history_answers()
        _fake_git(module, monkeypatch, answers)
        module.sweep("origin/main", write=True)
        files = {p.name: p.read_text(encoding="utf-8") for p in tmp_path.rglob("*") if p.is_file()}
        capsys.readouterr()

        # Main has now swept too: its tip holds none of the three.
        answers[("ls-tree", "origin/main", "changelog.d/")] = _ls_tree()
        module.sweep("origin/main", write=True)

        assert "Nothing to sweep" in capsys.readouterr().out
        assert {p.name: p.read_text(encoding="utf-8") for p in tmp_path.rglob("*") if p.is_file()} == files


def describe_main():
    def it_defaults_to_a_plan_against_origin_main(monkeypatch):
        module = _load_script()
        calls: list[tuple[str, bool]] = []
        monkeypatch.setattr(module, "sweep", lambda ref, *, write: calls.append((ref, write)))

        module.main([])

        assert calls == [("origin/main", False)]

    def it_passes_the_ref_and_the_write_flag_through(monkeypatch):
        module = _load_script()
        calls: list[tuple[str, bool]] = []
        monkeypatch.setattr(module, "sweep", lambda ref, *, write: calls.append((ref, write)))

        module.main(["--ref", "main", "--write"])

        assert calls == [("main", True)]
