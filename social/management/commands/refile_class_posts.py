"""The one-off refile after #1551 part 2 (``social.refile``): keys, the Dec 5 imports, replaced Inbox posts,
then a refresh of every class.

    python manage.py refile_class_posts                      # dry run: prints every row it would touch
    python manage.py refile_class_posts --apply              # does it; safe to run again
    python manage.py refile_class_posts --link 41=224 --apply   # link import post 41 to class 224 by hand

A posted, publishing or declined post is never changed, and a scheduled one never moves; imports keep the
slides they were made with.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from social import refile


def _link(text: str) -> tuple[int, int]:
    post, _, record = text.partition("=")
    if not (post.isdigit() and record.isdigit()):
        raise CommandError(f"--link takes <post>=<class>, both numbers (got {text!r}).")
    return int(post), int(record)


class Command(BaseCommand):
    help = "Give filed class posts their class and key, link the Dec 5 imports, and refile every class (#1551)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--apply", action="store_true", help="Write the plan. Without it, only print it.")
        parser.add_argument(
            "--link", action="append", default=[], help="<post>=<class>: link an import the match can't find."
        )
        parser.add_argument(
            "--allow-unlinked",
            action="store_true",
            help="Apply even while an import with dates ahead is unlinked (the refile may file a copy beside it).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        result = refile.plan(dict(_link(text) for text in options["link"]))
        for line in result.lines():
            self.stdout.write(line)
        if not options["apply"]:
            self.stdout.write("Dry run: nothing was written. Run again with --apply to do it.")
            return
        try:
            log = refile.apply(result, allow_unlinked=options["allow_unlinked"])
        except refile.RefileRefused as refused:
            raise CommandError(str(refused)) from refused
        for line in log:
            self.stdout.write(f"   {line}")
        self.stdout.write("Applied.")
