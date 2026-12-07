"""BDD specs for ``.github/scripts/migration_merge.py`` (#1496).

Named without the word that would mark it a schema-rewinding spec (root conftest.py), which it is not.

The script writes the merge migration when two merged pull requests leave one app with two leaf
migrations, and the pull request that carries it. What matters: the merge gets the house name,
a later push finds the same branch (so no second pull request opens), the description passes the
repository's own description check, and the selftest's planted leaf really splits the graph.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
from types import ModuleType

import pytest

_SCRIPTS = pathlib.Path(__file__).resolve().parents[2] / ".github" / "scripts"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def module() -> ModuleType:
    return _load("migration_merge")


CLASSES = {"classes": ["0118_classrecord_square_photo", "0118_classoffering_eventbrite_listing_insight"]}


def _app(root: pathlib.Path, app: str, *names: str) -> None:
    folder = root / app / "migrations"
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / f"{name}.py").write_text("")
    (root / "changelog.d").mkdir(exist_ok=True)


def describe_the_merge_name():
    def it_joins_the_last_two_words_of_each_leaf_in_order(module):
        assert module.merge_name(CLASSES["classes"]) == "merge_listing_insight_and_square_photo"

    def it_keeps_a_one_word_leaf_whole(module):
        assert module.merge_name(["0303_initial", "0303_b"]) == "merge_b_and_initial"

    def it_falls_back_to_the_full_name_when_nothing_follows_the_number(module):
        assert module.short("0303") == "0303"


def describe_the_title():
    def it_reads_like_1495_for_two_leaves_with_one_number(module):
        assert module.title(CLASSES) == "[classes] Merge the two classes 0118 migration branches so main deploys again"

    def it_names_both_numbers_and_spells_three(module):
        conflicts = {"core": ["0153_a", "0154_b", "0153_c"]}
        assert (
            module.title(conflicts)
            == "[core] Merge the three core 0153 and 0154 migration branches so main deploys again"
        )

    def it_uses_digits_past_four(module):
        conflicts = {"core": [f"0153_{letter}" for letter in "abcde"]}
        assert "Merge the 5 core 0153" in module.title(conflicts)

    def it_lists_every_app_when_several_split(module):
        conflicts = {"membership": ["0303_a", "0303_b"], "classes": ["0118_a", "0118_b"]}
        assert module.title(conflicts) == "Merge the split classes, membership migration branches so main deploys again"


def describe_the_branch():
    def it_is_the_same_for_the_same_leaves_in_any_order(module):
        reordered = {"classes": list(reversed(CLASSES["classes"]))}
        assert module.branch(CLASSES) == module.branch(reordered)
        assert module.branch(CLASSES).startswith("migration-merge/classes-0118-")

    def it_differs_when_another_leaf_joins(module):
        more = {"classes": [*CLASSES["classes"], "0118_third"]}
        assert module.branch(more) != module.branch(CLASSES)

    def it_names_both_numbers_when_they_differ(module):
        assert module.branch({"core": ["0153_a", "0154_b"]}).startswith("migration-merge/core-0153-0154-")


def describe_plan():
    def it_writes_nothing_when_the_graph_is_whole(module, tmp_path):
        calls: list[tuple[str, str]] = []
        state = module.plan({}, lambda app, name: calls.append((app, name)), tmp_path)
        assert state == {"conflicts": {}, "files": [], "branch": "", "title": ""}
        assert calls == []

    def it_merges_each_app_and_writes_one_internal_fragment(module, tmp_path):
        _app(tmp_path, "classes", *CLASSES["classes"])

        def make_merge(app: str, name: str) -> None:
            (tmp_path / app / "migrations" / f"0119_{name}.py").write_text("")

        state = module.plan(CLASSES, make_merge, tmp_path)
        fragment = f"changelog.d/{state['branch'].removeprefix('migration-merge/')}-migration-merge.toml"
        assert state["files"] == ["classes/migrations/0119_merge_listing_insight_and_square_photo.py", fragment]
        assert (tmp_path / fragment).read_text() == 'bump = "patch"\naudience = "internal"\n'
        assert state["title"] == module.title(CLASSES)
        assert state["conflicts"] == {"classes": sorted(CLASSES["classes"])}


def describe_the_body():
    def _state(module, tmp_path):
        _app(tmp_path, "classes", *CLASSES["classes"])
        return module.plan(
            CLASSES,
            lambda app, name: (tmp_path / app / "migrations" / f"0119_{name}.py").write_text(""),
            tmp_path,
        )

    def it_passes_the_repositorys_description_check(module, tmp_path):
        text = module.body(_state(module, tmp_path), "exit 0", "No changes detected", "https://run")
        assert _load("check_pr_description").description_errors(text) == []

    def it_reports_the_verification_and_both_leaves(module, tmp_path):
        text = module.body(_state(module, tmp_path), "exit 0", "No changes detected", "https://run")
        assert "on an empty SQLite database: exit 0." in text
        assert "`makemigrations --check --dry-run`: No changes detected." in text
        assert "`0118_classrecord_square_photo`" in text
        assert "**Guidance:** none" in text


def describe_the_selftest_leaf():
    def it_writes_a_sibling_with_the_leafs_parents(module, tmp_path):
        _app(tmp_path, "core")
        written = module.plant_selftest_leaf(
            "core", "0153_merge_core_leaves", [("core", "0152_b"), ("auth", "0012_x")], tmp_path
        )
        assert written == "core/migrations/0153_selftest_branch.py"
        source = (tmp_path / written).read_text()
        assert "('auth', '0012_x'),\n        ('core', '0152_b'),\n" in source
        assert "operations = []" in source


def describe_main():
    def it_prints_the_body_from_the_state_file(module, tmp_path, monkeypatch, capsys):
        state = tmp_path / "state.json"
        _app(tmp_path, "classes", *CLASSES["classes"])
        written = module.plan(
            CLASSES, lambda app, name: (tmp_path / app / "migrations" / f"0119_{name}.py").write_text(""), tmp_path
        )
        state.write_text(json.dumps(written))
        monkeypatch.setenv("MIGRATE_RESULT", "exit 0")
        monkeypatch.setenv("CHECK_RESULT", "No changes detected")
        monkeypatch.setenv("RUN_URL", "https://run")
        assert module.main(["body", str(state)]) == 0
        assert capsys.readouterr().out.startswith("**Summary:**")

    def it_reports_a_whole_graph_on_this_repository(module, tmp_path, capsys):
        state = tmp_path / "state.json"
        assert module.main(["plan", str(state)]) == 0
        assert json.loads(state.read_text())["files"] == []
        assert "one leaf per app" in capsys.readouterr().out

    def it_plants_detects_and_merges_in_the_selftest(module, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(module, "ROOT", tmp_path)
        _app(tmp_path, "core")
        made: list[tuple[str, str]] = []
        monkeypatch.setattr(module, "_make_merge", lambda app, name: made.append((app, name)))
        monkeypatch.setattr(
            module,
            "_django_conflicts",
            lambda selftest: (
                {selftest: ["0153_merge_core_leaves", "0153_selftest_branch"]},
                "core/migrations/0153_selftest_branch.py",
            ),
        )
        state = tmp_path / "state.json"
        assert module.main(["plan", str(state), "--selftest", "core"]) == 0
        assert made == [("core", "merge_core_leaves_and_selftest_branch")]
        assert json.loads(state.read_text())["planted"] == "core/migrations/0153_selftest_branch.py"
        assert "[core] Merge the two core 0153" in capsys.readouterr().out

    def it_fails_the_selftest_when_the_planted_leaf_is_not_seen(module, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(
            module, "_django_conflicts", lambda selftest: ({}, "core/migrations/0153_selftest_branch.py")
        )
        assert module.main(["plan", str(tmp_path / "state.json"), "--selftest", "core"]) == 1
        assert "was not detected" in capsys.readouterr().err


def describe_the_django_side():
    def it_plants_the_selftest_leaf_beside_the_apps_real_leaf(module, tmp_path, monkeypatch):
        """ROOT points at a scratch folder, so the leaf lands there and the repository is untouched."""
        monkeypatch.setattr(module, "ROOT", tmp_path)
        _app(tmp_path, "hours")
        conflicts, planted = module._django_conflicts("hours")
        assert planted.startswith("hours/migrations/") and planted.endswith("_selftest_branch.py")
        assert "dependencies = [" in (tmp_path / planted).read_text()
        assert conflicts == {}

    def it_finds_no_conflict_on_this_repository_without_a_selftest(module):
        conflicts, planted = module._django_conflicts(None)
        assert conflicts == {}
        assert planted is None

    def it_hands_merge_the_name_and_no_prompt(module, monkeypatch):
        seen: dict[str, object] = {}

        def call_command(*args: object, **kwargs: object) -> None:
            seen["args"], seen["kwargs"] = args, kwargs

        monkeypatch.setattr("django.core.management.call_command", call_command)
        module._make_merge("classes", "merge_a_and_b")
        assert seen["args"] == ("makemigrations", "classes")
        assert seen["kwargs"] == {"merge": True, "interactive": False, "name": "merge_a_and_b", "verbosity": 0}
