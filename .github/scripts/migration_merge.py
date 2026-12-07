"""Write the merge migration when main's migration graph has split (#1496).

Two pull requests built from the same main each add the next migration of one app, both pass
alone, both merge, and Render's deploy stops at ``migrate`` with "Conflicting migrations detected;
multiple leaf nodes" while production keeps the old release. The merge queue that once caught this
is off by Felix's choice, so ``.github/workflows/migration-merge.yml`` runs this on every push to
main instead.

``plan`` loads the graph against whatever ``DATABASE_URL`` says (the workflow gives it a throwaway
SQLite file), and for each app with more than one leaf runs ``makemigrations <app> --merge`` under
the house name (``0119_merge_eventbrite_insight_and_square_photo.py``), writes one internal
changelog fragment, and records what it did in a JSON file. ``body`` turns that file and the
workflow's verification results into the pull request description. ``--selftest`` first writes a
second leaf into one app of the runner's checkout, so the whole path can be proved on a clean main.

Usage, from the repository root:
``python .github/scripts/migration_merge.py plan <state.json> [--selftest <app>]`` and
``python .github/scripts/migration_merge.py body <state.json>`` with ``MIGRATE_RESULT``,
``CHECK_RESULT`` and ``RUN_URL`` in the environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[2]

#: Spelled-out counts for the title; past these the digit reads fine.
COUNTS = {2: "two", 3: "three", 4: "four"}

FRAGMENT = 'bump = "patch"\naudience = "internal"\n'

SELFTEST_NAME = "selftest_branch"

#: ``{app: [leaf migration names]}``, the shape Django's ``MigrationLoader.detect_conflicts`` returns.
Conflicts = Mapping[str, Sequence[str]]


def number(leaf: str) -> str:
    """The number prefix of a migration name: ``0118`` of ``0118_classrecord_square_photo``."""
    return leaf.split("_", 1)[0]


def short(leaf: str) -> str:
    """The last two words of a migration name after its number: ``square_photo``."""
    words = leaf.split("_")[1:]
    return "_".join(words[-2:]) or leaf


def merge_name(leaves: Sequence[str]) -> str:
    """The ``--name`` for the merge, in the house style: ``merge_listing_insight_and_square_photo``."""
    return "merge_" + "_and_".join(short(leaf) for leaf in sorted(leaves))


def numbers(leaves: Sequence[str]) -> str:
    """The leaves' numbers for prose: ``0118``, or ``0118 and 0119`` when they differ."""
    distinct = sorted({number(leaf) for leaf in leaves})
    return " and ".join(distinct)


def branch(conflicts: Conflicts) -> str:
    """The branch the merge goes on, one per set of leaves, so a later push finds the open PR."""
    apps = sorted(conflicts)
    key = ";".join(f"{app}:{','.join(sorted(conflicts[app]))}" for app in apps)
    digest = hashlib.sha1(key.encode()).hexdigest()[:8]
    label = "-".join(f"{app}-{numbers(conflicts[app]).replace(' and ', '-')}" for app in apps)
    return f"migration-merge/{label}-{digest}"


def title(conflicts: Conflicts) -> str:
    """The pull request title, in the shape of #1495's."""
    apps = sorted(conflicts)
    if len(apps) == 1:
        app = apps[0]
        leaves = conflicts[app]
        count = COUNTS.get(len(leaves), str(len(leaves)))
        return f"[{app}] Merge the {count} {app} {numbers(leaves)} migration branches so main deploys again"
    return f"Merge the split {', '.join(apps)} migration branches so main deploys again"


def body(state: Mapping[str, Any], migrate_result: str, check_result: str, run_url: str) -> str:
    """The pull request description, in the shape CONTRIBUTING.md sets and #1495 used."""
    conflicts: Conflicts = state["conflicts"]
    files: Sequence[str] = state["files"]
    apps = sorted(conflicts)
    found = "; ".join(f"{app}: {', '.join(f'`{leaf}`' for leaf in sorted(conflicts[app]))}" for app in apps)
    merges = [path for path in files if "/migrations/" in path]
    fragment = next(path for path in files if path.startswith("changelog.d/"))
    listed = ", ".join(f"`{path}`" for path in merges)
    solution = [
        f"- {listed}: an empty merge migration per app (`makemigrations --merge`).",
        f"- `{fragment}`: an internal fragment.",
    ]
    return "\n".join(
        [
            f"**Summary:** An empty merge migration joins the split {', '.join(apps)} migrations so main deploys again.",
            "",
            f"**Area:** {', '.join(apps)} migrations",
            "",
            "**Guidance:** none",
            "",
            "### Problem",
            f"Main has more than one leaf migration ({found}). Render's deploy stops at `migrate` before "
            "applying anything, so production keeps the last release and every merge since is not live.",
            "",
            "### Solution",
            *solution,
            "",
            "### Impact / Risks",
            "On deploy, production applies the migrations merged since the split plus this empty one. "
            "Opened by `migration-merge.yml`, which never merges.",
            "",
            "### Verification",
            f"- `manage.py migrate` on an empty SQLite database: {migrate_result}.",
            f"- `makemigrations --check --dry-run`: {check_result}.",
            f"- Run: {run_url}",
            "",
        ]
    )


def plant_selftest_leaf(app: str, leaf: str, parents: Sequence[tuple[str, str]], root: pathlib.Path) -> str:
    """Write a second migration beside ``leaf`` with its parents, so ``app`` has two leaves.

    Returns the path written, relative to ``root``. Only ever done in a runner's throwaway checkout.
    """
    path = root / app / "migrations" / f"{number(leaf)}_{SELFTEST_NAME}.py"
    dependencies = "".join(f"        ({parent_app!r}, {name!r}),\n" for parent_app, name in sorted(parents))
    path.write_text(
        "from django.db import migrations\n\n\n"
        "class Migration(migrations.Migration):\n"
        f"    dependencies = [\n{dependencies}    ]\n\n"
        "    operations = []\n"
    )
    return str(path.relative_to(root))


def plan(
    conflicts: Conflicts,
    make_merge: Callable[[str, str], None],
    root: pathlib.Path,
) -> dict[str, Any]:
    """Write a merge per conflicting app and one fragment; return what was written.

    ``make_merge(app, name)`` runs ``makemigrations <app> --merge --noinput --name <name>``.
    """
    if not conflicts:
        return {"conflicts": {}, "files": [], "branch": "", "title": ""}
    before = {path.relative_to(root) for path in root.glob("*/migrations/*.py")}
    for app in sorted(conflicts):
        make_merge(app, merge_name(conflicts[app]))
    after = {path.relative_to(root) for path in root.glob("*/migrations/*.py")}
    name = branch(conflicts)
    fragment = f"changelog.d/{name.removeprefix('migration-merge/')}-migration-merge.toml"
    (root / fragment).write_text(FRAGMENT)
    files = sorted(str(path) for path in after - before) + [fragment]
    return {
        "conflicts": {app: sorted(leaves) for app, leaves in conflicts.items()},
        "files": files,
        "branch": name,
        "title": title(conflicts),
    }


def _django_conflicts(selftest: str | None) -> tuple[Conflicts, str | None]:
    """The graph's conflicts, after planting a second leaf in ``selftest``'s app when given."""
    import django
    from django.db.migrations.loader import MigrationLoader

    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plfog.settings")
    django.setup()
    planted = None
    if selftest:
        graph = MigrationLoader(None, ignore_no_migrations=True).graph
        (leaf_app, leaf) = graph.leaf_nodes(selftest)[0]
        planted = plant_selftest_leaf(
            selftest, leaf, [parent.key for parent in graph.node_map[(leaf_app, leaf)].parents], ROOT
        )
    return MigrationLoader(None, ignore_no_migrations=True).detect_conflicts(), planted


def _make_merge(app: str, name: str) -> None:
    from django.core.management import call_command

    call_command("makemigrations", app, merge=True, interactive=False, name=name, verbosity=0)


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["plan", "body"])
    parser.add_argument("state", type=pathlib.Path)
    parser.add_argument("--selftest", metavar="APP", help="plant a second leaf in APP first")
    args = parser.parse_args(argv)

    if args.command == "body":
        state = json.loads(args.state.read_text())
        print(body(state, os.environ["MIGRATE_RESULT"], os.environ["CHECK_RESULT"], os.environ["RUN_URL"]))
        return 0

    conflicts, planted = _django_conflicts(args.selftest)
    if args.selftest and args.selftest not in conflicts:
        print(f"Selftest failed: the leaf planted at {planted} was not detected as a conflict.", file=sys.stderr)
        return 1
    state = plan(conflicts, _make_merge, ROOT)
    state["planted"] = planted
    args.state.write_text(json.dumps(state, indent=2))
    if conflicts:
        print(f"{state['title']}\n" + "\n".join(f"  wrote {path}" for path in state["files"]))
    else:
        print("The migration graph has one leaf per app.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
